# llm-ferry — deep dives

Forensic internals moved out of the [README](../README.md) so it stays scannable. Content is preserved verbatim from the README as of v1.37.0; section order follows the README narrative.

## Contents

- [Claude Code wiring & the ChatGPT bridge](#claude-code-wiring--the-chatgpt-bridge)
- [opencode takeover scopes](#opencode-takeover-scopes)
- [Catching a client up later](#catching-a-client-up-later)
- [Removing it from a client](#removing-it-from-a-client)
- [Reading what the clients sent](#reading-what-the-clients-sent)
- [Catching the host up](#catching-the-host-up)
- [Promoting a client into a host](#promoting-a-client-into-a-host)
- [Route config forensics](#route-config-forensics)
- [The opencode goal-plugin install internals](#the-opencode-goal-plugin-install-internals)
- [The cline takeover internals](#the-cline-takeover-internals)
- [Codex wiring](#codex-wiring)
- [Prime Agent wiring](#prime-agent-wiring)
- [Agentic coding CLI wiring](#agentic-coding-cli-wiring)
- [Fleets — configuration detail](#fleets--configuration-detail)
- [Event tap, schema repair & attribution](#event-tap-schema-repair--attribution)
- [Encrypted drop — crypto detail](#encrypted-drop--crypto-detail)
- [Reverse expose — how the bytes move](#reverse-expose--how-the-bytes-move)
- [What `ferry install` leaves out](#what-ferry-install-leaves-out)
- [Fewer front door workers](#fewer-front-door-workers)
- [Local model known issues](#local-model-known-issues)
- [Ports](#ports)
- [Test suite detail](#test-suite-detail)

## Claude Code wiring & the ChatGPT-bridge

**Claude Code works too, as of v1.20.** The ferry endpoint speaks the Anthropic
`/v1/messages` protocol, so Claude Code can run on the ferry backend with no
changes to `claude` itself. When `claude` is installed, the bootstrap also
installs three wrappers into `~/.zshrc` (skip with `--no-claude`):

- `claude-ferry` — the **cloud lanes**: `heavy` drives, `flash` covers background
  tasks and subagents. Select `medium` explicitly for substantive coding or reviews.
- `claude-ferry-local` — the **GPU lanes**: `local-orch` drives, `local-sub` fans
  out. Nothing leaves the host.
- `claude-ferry-super` — the **cheapest cloud profile**, new in v1.21: `heavy`
  drives, `super-flash` covers background tasks and subagents.

Both point Claude Code at the host with `ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN`
scoped to the child process, with the compatibility flags a non-Anthropic backend
needs (`CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`, and
`CLAUDE_CODE_DISABLE_THINKING=1` on the local lanes). Bare `claude` is deliberately
untouched — it's your personal tool. The host gets the same wrappers via
`ferry install` / `ferry update`, pointed at `127.0.0.1:8090`, and
`client-reset.sh` re-applies the wiring so `ferry update` delivers it to existing
clients whose `client.json` has `"claude_mode": "full"` (`"codex_mode"` for the Codex
wrappers). With `none` or no such field it leaves the block as it is: run `ferry claude`
or `ferry codex`, or the bootstrap one-liner again.

**The wrappers hold no machine name and no key.** `claude-ferry*` and `codex-ferry*`
look both up in `~/.config/ferry` each time they run, so one `~/.zshrc` can be shared
between machines through a dotfiles repo:

| | With `client.json` (a client) | Without (the host) |
|---|---|---|
| name (`X-Ferry-Client`) | its `name`, else the short hostname in lower case | `host` |
| key | its `api_key`, else its `master_key`, else `local` | `local` |

A key given with `ferry claude --key K` or `ferry codex --key K` wins over both. It is
kept in `~/.config/ferry/claude.key` or `codex.key` (mode 0600), and the next run
without `--key` removes it. A changed key in `client.json` is used at the next launch,
with no setup to rerun. If one of these files is there but can't be read, the wrapper
says so and starts nothing. The endpoint's host and port are still fixed text in the
block.

For ChatGPT subscription deployments, the host preserves Claude Code's system
prompt blocks as Responses `developer` messages. The ChatGPT endpoint rejects
`system` input messages; this provider-specific compatibility hook runs after
lane selection and also covers ChatGPT fallback hops. Other providers keep
their normal role translation. The regression test
`python lib/ferry-chatgpt-compat.test.py` exercises the actual translation
adapters when run with the host's LiteLLM Python environment.

**The ChatGPT bridge no longer impersonates the Codex CLI, as of v1.31.**
litellm 1.99.0 ships a copy of the Codex CLI's built-in system prompt
(`litellm/llms/chatgpt/common_utils.py:25-42`) and its Responses transform
(`responses/transformation.py:76-82`) prepends that text to `instructions` on
every request to `chatgpt.com/backend-api/codex` — ahead of the client's own
system prompt — so `heavy`, `medium`, and `flash` on the ChatGPT subscription
all told the model it was "Codex, based on GPT-5 ... running as a coding agent
in the Codex CLI", with editing rules that exist in no file on the machine.
`ferry_front.py` now sets `CHATGPT_DEFAULT_INSTRUCTIONS` in the process
environment before uvicorn spawns its workers (the plain-litellm fallback
launch in `ferry-serve.zsh` exports it too), and litellm serves that text
instead of its own. Resolution order: `FERRY_CHATGPT_INSTRUCTIONS=off` keeps
litellm's Codex block; an operator's own `CHATGPT_DEFAULT_INSTRUCTIONS` is
respected untouched; `FERRY_CHATGPT_INSTRUCTIONS=<path>` reads that file;
otherwise ferry reads `~/.config/ferry/chatgpt-instructions.txt` if present
and non-blank, falling back to the shipped `front/chatgpt-instructions.txt` —
a short notice that the client is talking to llm-ferry, not the Codex CLI, and
that the client's own system prompt is what actually governs the session. The
launch log names the source it picked: `[front] chatgpt instructions:
<source>`. **Verify it** by asking any ChatGPT-bridge lane, with a plain
system prompt, "Answer with exactly one word, yes or no: do the instructions
you were given before this conversation say that you are running in the Codex
CLI?" — a host on v1.30.x answers yes, a host on v1.31.0 answers no.

**The host gets these too, as of v1.17.** `ferry opencode` deliberately wires the
host to its own endpoint, so the host drives the local lanes exactly like a client
does — but the wrappers were written only by `client-bootstrap.sh`, leaving a host
with the two profile files and no way to select between them. `ferry install` and
`ferry update` now install them (named wrappers only; bare `opencode` is left
alone, since a host that exports `OPENCODE_CONFIG` chose that deliberately). They
land under the same `# >>> ferry opencode profiles >>>` marker the client uses, so
a hand-wired block from before this change is absorbed rather than duplicated.

**Screenshots and PDFs reach the cloud lanes only because the config says so.**
opencode gates attachments on the provider entry's `modalities.input`, and a
custom provider gets no fallback from models.dev, so a lane declared without it
has `capabilities.input.image == false`. opencode then still reads the pasted
screenshot with its Read tool — and swaps the image for the text `ERROR: Cannot
read "x.png" (this model does not support image input). Inform the user.` before
the request leaves the laptop. The model dutifully reports it cannot see the
screenshot, and nothing on the host ever saw an image: the front and LiteLLM's
Chat→Responses bridge pass `image_url` parts, tool-result images, Anthropic image
blocks, and `file` PDFs through to GPT-6 Astra and the Gemini worker lanes
unchanged (all six shapes probed 2026-09-05 with a no-attachment control).
`ferry opencode` writes `modalities: {input: [text, image, pdf]}` on the three
default cloud role lanes. `medium` intentionally stays text-only in the generated
config: its domestic Terra route accepts attachments, but the optional international
GLM-5.3 route does not, and one config can select either fleet per request. A client
wired before the attachment declaration needs a `ferry update` (which re-runs the
takeover) or a plain `ferry opencode` re-run to pick it up. The GPU pair stays
text-only on purpose: the mlx servers behind it reject image input.

## opencode takeover scopes

A re-run or `ferry update` keeps agents and permission rules ferry didn't write. Ferry stores no record of its own entries; it recognises them by value, so configs from older versions work the same way:

| In `opencode.json` | What a run does |
|---|---|
| `model`, `small_model` | replaced |
| top-level `permission` | set to `"allow"` when absent, otherwise kept |
| a ferry-managed agent (`build`, `plan`, `explore`, `light`, `standard`, `compaction`, `title`, `summary`) with a `ferry/...` model or none | model updated, every other key kept. `light` and `standard` also get ferry's description, unless you wrote your own |
| the same agent with another provider's model | kept whole |
| `general` | disabled, unless you set `disable` yourself, gave it another provider's model, or gave it a prompt or description with no `ferry/...` model |
| any other agent | kept whole |
| `standard` when the host's lane list can't be read | kept if it has a model. `--small-model`, `--super` and `--local` still apply |

The default above assumes the client's opencode is yours to wire. On a laptop that already has its own opencode setup, narrow the scope — the flag goes after `zsh -s --`:

```bash
curl -fsSL http://your-mac.local:8095/client-bootstrap.sh | zsh -s -- --profiles-only
curl -fsSL http://your-mac.local:8095/client-bootstrap.sh | zsh -s -- --no-opencode
```

| Scope | Writes | Leaves alone |
|---|---|---|
| *(default)* | `~/.config/opencode/opencode.json`, both ferry profiles, all three `~/.zshrc` wrappers, the guardrail files | — |
| `--profiles-only` | `~/.config/ferry/opencode-{cloud,local}.json`, the two **named** wrappers, `host-code` → `opencode-cloud` | everything under `~/.config/opencode`; bare `opencode` keeps your config |
| `--no-opencode` | the `ferry` CLI and `~/.config/ferry/client.json`, nothing else | every opencode file, ferry's own profiles included |

Under `--profiles-only` the lanes are opt-in per invocation — `opencode-cloud` / `opencode-local`, or `OPENCODE_CONFIG=~/.config/ferry/opencode-cloud.json opencode …` without the wrappers.

The local-lane guardrails (`/fan-out` and the `spawning-subagents` skill) live in `~/.config/opencode/`, so they follow the scope: on by default, off in the two narrow modes. They only *add* files, so `--with-guardrails` opts back into them, and `--no-guardrails` out.

The `using-the-goal-plugin` skill isn't gated on the *guardrails* switch — it follows the plugin, so a `--no-guardrails` client still gets it, since a plugin without its doctrine is the case the file exists to close. It is still gated on the **scope**, for the reason the guardrails are: opencode discovers skills only under its own global config dir (`ConfigPaths.directories()` is `Global.Path.config` plus the project/home `.opencode` dirs — the directory holding an `$OPENCODE_CONFIG` profile is never scanned), and `~/.config/opencode` is exactly what `--profiles-only` exists to leave alone. So the default scope installs it and both narrow scopes skip it, each saying so.

The chosen scope is recorded in `client.json` as `opencode_mode`, which is what keeps the catch-up below from silently re-widening the machine.

## Catching a client up later

When the host changes — new lanes, a re-pointed alias, a newer `ferry` — an already-bootstrapped client catches up with:

```bash
curl -fsSL http://your-mac.local:8095/client-reset.sh | zsh
```

It re-pulls the CLI and re-applies the opencode takeover. It does **not** touch `~/.zshrc`, rewrite `client.json`, or prompt for anything — it reuses the profile the bootstrap left behind. Re-run the bootstrap instead if the machine is new or the shell wrappers need refreshing.

**It re-applies the scope, not the maximum.** `opencode_mode` from `client.json` decides which configs get written: `full` (or a profile from before the key existed) does all three, `profiles` does only ferry's own two, `none` re-pulls the CLI and writes no config at all. The same three flags override it for one run — `client-reset.sh --profiles-only` — without rewriting the profile, so an override can't quietly redefine the machine.

**Why the CLI is re-pulled first, always:** `ferry opencode` is what performs the takeover, so an out-of-date CLI quietly does the *old* thing and reports success either way. The download is validated (shebang, `cmd_opencode` present, `zsh -n` clean) before it replaces the working binary, so a share server that is down cannot leave you with an HTML error page named `ferry`.

## Removing it from a client

```bash
curl -fsSL http://your-mac.local:8095/client-cleanup.sh | zsh -s -- --dry-run   # print, change nothing
curl -fsSL http://your-mac.local:8095/client-cleanup.sh | zsh                   # apply
```

The inverse of the bootstrap, and scope-agnostic: it removes whatever is actually there, so it undoes a default install, a `--profiles-only` one, and a `--no-opencode` one without being told which. Out go the `ferry` CLI, `~/.config/ferry` (profile, lane profiles, snapshots, telemetry), the `~/.zshrc` wrapper block and `host-code` alias, and the guardrail files and the `using-the-goal-plugin` skill — under both the `skill/` and `skills/` spellings, since the two installers disagree.

It edits `~/.config/opencode/opencode.json` **surgically**: the provider ferry wrote (the `ferry` provider entry), the goal-plugin entry it appended to `plugin`, and the `/goal` command it merged into `command` are removed, the file is snapshotted to `.<UTC>.jsonc` first, and a config with nothing ferry-shaped in it is left byte-identical. Your own providers, MCP servers and commands survive.

The TUI half is taken out of `~/.config/opencode/tui.json` too — since v1.30.3 that entry is a `file://` URL to the ferry-managed copy under `~/.local/share/ferry/opencode-goal-plugin`, and the copy itself is deleted along with it; the file goes outright when the entry was all it held. Two things are ferry's to remove and two are not: a **local filesystem path** to your own fork of the plugin is never touched (ferry's copy carries a `.ferry-goal-plugin` marker; a path without one is yours), and a `/goal` command you edited stays exactly as you wrote it — only the verbatim one ferry wrote goes.

Two things it deliberately keeps: the `opencode` binary (not ferry's to uninstall) and `~/.local/share/opencode`, your session history — `--full --yes` is the only way to delete that, and `--full` without `--yes` is refused outright so a piped fat-finger can't wipe it.

### The marked blocks in `~/.zshrc`

`ferry env --write`, `ferry opencode --wrappers`, `ferry claude`, `ferry codex`, `client-bootstrap.sh` and `client-cleanup.sh` each replace or remove the lines between their own markers (`# >>> ferry … >>>` and `# <<< ferry … <<<`), plus old ferry alias lines that would clash with the wrappers, through one helper, `_ferry_rc_edit` (`lib/ferry-rcblock.zsh`; the two scripts carry a copy because they are piped into `zsh`).

- **Damaged markers change nothing.** With a marker missing, there twice, out of order, or another ferry marker inside the block, ferry leaves the file as it is, names the marker and its line, says how to fix it, and exits non-zero. The two scripts and `ferry install` finish their other steps first.
- **Every rewrite keeps a backup** of the old file as `~/.zshrc.ferry.<UTC time>.bak`, mode 0600. It can hold a ferry key, because the blocks written up to v1.56.3 did. ferry never deletes these. Once a device key is in use, the next `ferry claude` or `ferry codex` blanks an old master key in them.
- **The new file replaces the old one in one step**, with the same mode, and a symlinked `~/.zshrc` stays a symlink. A run that would change nothing writes nothing. The one thing added without a backup is at the end of the file: the `host-code` alias and the `PATH` line, which `client-bootstrap.sh` appends when they are missing.

## Reading what the clients sent

On the **host**:

```bash
ferry inbox            # index the 20 most recent entries, dated and attributed
ferry inbox -n 3       # the last three, in full
ferry inbox -f         # follow new ones as they land
ferry inbox --all      # every entry
ferry inbox --path     # the two files this reads
```

The answer lives in two files and neither holds all of it. `~/.config/ferry/client_logs.txt` has every body verbatim, append-only — but the `/hq` handler writes a delimiter and the body, **no timestamp and no client IP**. The share server's access log has both, and is **truncated on every `ferry share` restart**. So `ferry inbox` aligns them from the *end*: the receipts still in the access log belong to the most recent entries, and everything older is printed as `—` rather than given a borrowed date.

Two details that would otherwise skew it: a `POST /hq` that returned non-200 means the handler raised and **no entry was written**, so those are counted separately (`WARNING: N POST(s) … returned an error`) instead of consuming a slot; and every `share-*.log` is read, not just the default port's, because `ferry share` scans upward when its port is taken.

```
 11  28/Aug 17:47  192.168.1.42     ########## HANDOFF FILE: prxref-HANDOFF.md ##########
 12  28/Aug 17:47  192.168.1.42     ########## HANDOFF FILE: reverse-expose-handoff.md ##
 13  28/Aug 17:50  127.0.0.1        self-test
```

## Catching the host up

The host's counterpart to `client-reset.sh`, and deliberately not its mirror — the host has nothing to download, because `~/.local/bin/ferry` is a symlink into the checkout. Its staleness comes from somewhere else: `ferry` out of sync with `lib/`, a `litellm.yaml` edit the running proxy never picked up, or a symlink that decayed into a plain copy.

```bash
ferry update --host         # update this existing host: rebuild, re-link, bounce proxy
ferry update --host --full  # same, plus reload ~16GB of GPU weights (slow, optional)
```

Update the host first, then catch each existing client up from that host:

```bash
ferry update --client       # update this existing client from its configured host
ferry status                 # verify host/client connectivity and served lanes
curl -sS http://your-mac.local:8090/v1/models  # add Authorization if the host requires it
```

The lower-level and recovery forms remain available when needed:

```bash
./host-reset.sh --no-pull   # host recovery/offline form; skips the git fast-forward
./host-reset.sh              # lower-level host reset (fast-forward, rebuild, re-link, bounce)
./host-reset.sh --full      # lower-level reset plus the slow ~16GB GPU reload
curl -fsSL http://your-mac.local:8095/client-reset.sh | zsh  # lower-level client reset
```

The local GPU lanes are **opt-in** (`FERRY_LOCAL=1` or `ferry up --with-local`); `--full` relaunches them only if you opted in or they were running when the reset began, otherwise it is a clean cloud-only restart. By default the MLX lanes are **left running**: `ferry up --route` re-reads the same `litellm.yaml` the stack uses, and litellm reaches the GPU lanes over HTTP on loopback, so a lane does not care that its front door restarted. Only `--full` reloads ~16GB of weights.

**The route config is validated before anything live is touched.** litellm does not check its config beyond parsing it, so a duplicate key, a dangling `model_group_alias`, a fallback naming a lane that does not exist, or an unset `os.environ/…` reference all start cleanly and then fail at request time, on one lane, looking exactly like a provider outage. `host-reset.sh` checks all four while the old proxy is still serving and aborts without restarting anything, so a bad edit costs a failed reset rather than an endpoint.

It then re-applies the opencode takeover to the host's own three configs — wiring the host to its own endpoint is the point of running one — and verifies against the live catalogue that every lane those configs name actually resolves. Hidden aliases are counted as resolvable (they never appear in `/v1/models` by design), and the local backends are probed **directly** on their own ports, because litellm lists `local-orch`/`local-sub` whether or not an MLX server is behind them.

`git pull --ff-only` runs first and never rebases or merges — divergence and uncommitted changes to tracked files stop the run, since both are decisions for a human. Being offline only warns.

## Promoting a client into a host

A laptop that has been a **client** of someone else's ferry can become a **host** of its own with one command. `ferry migrate` is the reverse of `client-bootstrap.sh`:

```bash
ferry migrate --dry-run   # print every step, change nothing (run this first)
ferry migrate             # do it (asks once before it starts)
ferry migrate --full      # ...and reload the GPU lanes at the end
```

A client's `ferry` is a lone script in `~/.local/bin` with no repo behind it, so `ferry migrate` first makes sure a checkout exists — the one this CLI already lives in, or one it clones to `--dir` (default `~/gdev/llm-ferry`, else `~/llm-ferry`) — then runs the engine, [`client-to-host.sh`](../client-to-host.sh), from it. Run that script directly if you already have the repo. In order it: carries the client's front-door master key forward into `~/.config/ferry/secrets.env` (a key already there wins; the value is never printed), seeds `~/.config/ferry/litellm.yaml` from the template if absent, runs `ferry install` from the checkout (OS-aware: uv + litellm everywhere, plus mlx-vlm and the ~16.6GB default models on macOS only; installs the host's shell wrappers at `127.0.0.1` and symlinks `ferry` into the checkout), then **archives `~/.config/ferry/client.json` to `client.json.pre-migrate.<UTC>`** — that one move is what leaves `CLIENT_MODE` (ferry decides host-vs-client purely on that file) — and runs `host-reset.sh` to validate the route config, bounce the proxy and share server, and re-wire opencode/claude at `127.0.0.1`. Because `host-reset` reads that bearer from the `client.json` this step just archived, a keyed front door would leave the host's own tools sending the `local` placeholder, so the migration re-applies the opencode/claude wiring with the master key as a final pass.

It is reversible: `mv ~/.config/ferry/client.json.pre-migrate.<UTC> ~/.config/ferry/client.json` puts the machine back to being a client. The archive happens **after** the dependency install and **before** the reset, so a failed install leaves a recoverable client and `host-reset.sh` never sees the `client.json` it refuses to run beside. If a run stops between the archive and a healthy endpoint, re-running `ferry migrate` reports the box already left client mode and points at `host-reset.sh` to finish, rather than migrating again.

## Route config forensics

**Worker pool (load-balanced).** The template ships `domestic.flash` as one primary deployment (GPT-5.6 Luna through OpenRouter, with throughput-based provider routing); any deployments you add **sharing the `domestic.flash` model_name** form a pool: `usage-based-routing-v2` sends each call to the least-used one (proactive even split), and on a `429` it cools the dead deployment out (`cooldown_time`) and rolls traffic to another. If you pool Gemini on a **native** key instead, **widen it with model ids, never with keys.** Google says it plainly — *"Rate limits are applied per project, not per API key"* — so a second key in the same project shares one bucket and buys nothing, and a second *project* to multiply the limit is circumvention under Google APIs ToS §2.d (nine burst-created projects suspended in one night, 2026-08-25, and the account's OAuth APIs restricted). But the limit is per-project-**per-model**: every model id carries its own RPM/TPM/RPD bucket, so pooling `gemini-3.8-flash` with, say, `gemini-3.5-flash` on **one** key is two independent buckets and nothing to circumvent. Pick members that are interchangeable for the lane's *role*, so a caller cannot tell which one answered. The other sanctioned lever is raising the paid tier on that one project (Tier 3 = 20M TPM).

**Only lanes are advertised.** `/v1/models` lists the lanes you mark `model_info: {public: true}` and nothing else. `router_settings.fallbacks` is keyed by model group: lanes with error-only hops must keep those hops out of the catalogue, while `super-flash` deliberately has an explicit empty entry (`[]`) and no hidden hop. A client that picks a fallback hop out of a model list gets a single provider with **no failover at all**, which defeats the chain. litellm has no setting for this (`hidden` applies to `model_group_alias` entries only), so `ferry up` serves litellm's own app through a small ASGI filter (`front/ferry_front.py`) that trims the listing. It is not a second process and not a reverse proxy — every request that is not the model listing goes to litellm untouched, so nothing sits between a client and a streamed token. Hiding is not removing: an unadvertised hop is still callable by name if you ask for it. If the filter cannot start, ferry says so and serves litellm directly rather than leaving the endpoint down.

**The driver lane has one hop, a deliberate override of the older no-chain policy (2026-09-05).** `heavy` (and the legacy `orch`/`orchestrator` names, resolved to `heavy` by the front door since fleets, 2026-09-04 — see [Fleets](../README.md#fleets)) runs on the ChatGPT subscription via litellm's native `chatgpt/` provider (`chatgpt/responses/gpt-6-astra`, device-code login at `~/.config/litellm/chatgpt/auth.json` — not an API key) at `reasoning_effort: xhigh`, the top effort value litellm's chat→responses bridge actually forwards (it silently drops `max`). Its single `router_settings.fallbacks` hop is `heavy-sol` (`chatgpt/responses/gpt-5.6-sol`, the previous driver model, same bridge, same `xhigh`): a spill changes the model but not the posture. Because the hop draws on the same subscription bucket, it covers a model-specific outage or a bad rollout of Astra, not an account-level quota `429`. The older rule (a driver that fails should error rather than silently continue on a model the user never chose) still governs everything beyond that one hop. The ChatGPT backend is also **streaming-only** on litellm 1.99.0 — a non-streamed call `500`s — which a streaming client never notices but rules out serving `heavy` to a non-streaming caller at all.

**Every cloud lane has a fallback entry.** `flash` runs GPT-5.6 Luna at `xhigh` (since 2026-09-05; `chatgpt/responses/gpt-5.6-luna` on this host, `openrouter/openai/gpt-5.6-luna` in the example) and falls back to `flash-gemini` (`openrouter/~google/gemini-flash-latest`, currently resolving to Gemini 3.8 Flash, routed to the fastest-throughput OpenRouter provider, `reasoning.effort: xhigh`), then `flash-terra` (GPT-5.6 Terra, `xhigh`). `super-flash` is always `openrouter/~google/gemini-flash-latest`, with `reasoning.effort: minimal` and `provider.sort: throughput`, in domestic and international fleets; its entry is deliberately `super-flash: []`, so it has no non-Gemini fallback. Non-empty fallbacks fire only when their primary errors — a `429`, a `5xx`, or a hard quota `403` — and are never public.

**OpenRouter hops route to the fastest provider.** One OpenRouter model id is served by many providers — GLM 5.3 Flash by 22 on 2026-09-02, from 111 tok/s at the top to 17 at the bottom — and OpenRouter's default picks among the *cheapest* of them, weighted by inverse-square price. **The OpenRouter deployments in the template**, including the `flash` primary and its Gemini/Terra hops, therefore carry `extra_body: {provider: {sort: throughput}}`, which is [OpenRouter's own provider-routing object](https://openrouter.ai/docs/features/provider-routing) forwarded verbatim by litellm: every request is re-ranked by each provider's p50 tokens/s over a rolling 5-minute window, on OpenRouter's side. Nothing in ferry polls or pins a provider name, so a provider that is rate-limited *this minute* is simply not at the top this minute — pinning `order: ["Baseten"]` (the fastest on the page) returned `429 temporarily rate-limited upstream` while `sort: throughput` on the same model was served by Friendli and Fireworks at once (verified 2026-09-02 through `ferry_front.py`, with an unsorted control lane landing on Z.AI). The trade is price: throughput sort ignores it, so a model with a discounted provider may be served at full rate instead. Drop the block from any deployment you would rather run cheap than fast.

**The local lanes are deliberately outside every fallback chain.** The whole point of naming `local-orch` or `local-sub` is that the request stays on your machine — so a stopped GPU lane surfaces as an error rather than quietly spending a cloud quota. Cloud lanes can use only their configured cloud hops; `super-flash` deliberately has none.

**⚠ An alias has no fallback chain.** `router_settings.model_group_alias` looks like the way to keep an old client-facing name working, and it does resolve — for *deployment selection* only. litellm reads the fallbacks map with the **raw model string the client sent, before any alias is resolved**:

```
router.py:6411   model_group = kwargs.get("model")      # "orchestrator"
router.py:6345   get_fallback_model_group(fallbacks, model_group)
router.py:6357   fallback_model_group is None -> raise original_exception
```

Alias → target resolution lives at `router.py:9278`, on the deployment-selection path that lookup never reaches. So an aliased lane matches no `fallbacks:` entry, its primary's error goes straight to the client, and the entire chain is skipped — silently, because the config and `/v1/models` both look correct. Verified 2026-08-28 against a live stack whose primary was quota-blocked: the alias returned `500`; the real `model_name` returned `200` from the second hop.

**Duplicate the deployment instead.** To keep a legacy name alive, give it a real `model_name` of its own rather than an alias — one extra block. (`heavy`'s own legacy names, `orch`/`orchestrator`, are the one case that needs no block at all: the front door's `LANE_ALIASES` map resolves them to `heavy` since fleets, 2026-09-04; the same map folds the generic `light`/`super-light` onto `flash`/`super-flash` — see [Fleets](../README.md#fleets).) A worker lane like `flash` still needs its **own** `fallbacks:` entry — not an alias of it — to keep failing over to its hop; here's the pattern for a hypothetical `flash-v1` rename:

```yaml
model_list:
  - model_name: flash-v1         # a legacy rename: same model, its OWN entry
    litellm_params: {model: openrouter/~google/gemini-flash-latest, api_key: os.environ/OPENROUTER_API_KEY, reasoning_effort: xhigh}
    model_info: {id: or-gemini-flash-v1}        # no public: true — not advertised

  - model_name: flash
    litellm_params: {model: openrouter/~google/gemini-flash-latest, api_key: os.environ/OPENROUTER_API_KEY, reasoning_effort: xhigh}
    model_info: {public: true, id: or-gemini-flash}
  - model_name: flash-terra      # the fallback hop — a real model_name, never public
    litellm_params: {model: openrouter/openai/gpt-5.6-terra, api_key: os.environ/OPENROUTER_API_KEY, reasoning_effort: xhigh}
    model_info: {id: or-terra-flash-fb}

router_settings:
  fallbacks: [{"flash": ["flash-terra"]}, {"flash-v1": ["flash-terra"]}, {"super-flash": []}]
```

`or-gemini-flash-v1`, `or-gemini-flash`, and `or-terra-flash-fb` above are just `model_info.id` — metric labels litellm stamps onto each deployment's Grafana series, not something a client ever sends.

**Never let a real model id become the name clients type.** It is tempting to name a lane after the model currently behind it, and it goes wrong the first time you re-point that lane: clients keep sending a vendor's model name and get someone else's model back, and nothing in `/v1/models` reveals the discrepancy. Name the *role* instead — a role survives the model behind it changing, which is the entire reason clients address lanes. `ferry opencode` enforces the same rule from the client side: it writes only lane names, never a model id.

**Keeping a lane out of the catalogue is a separate control** — the one an alias only appeared to offer. Omit `model_info: {public: true}` and `front/ferry_front.py` leaves the lane out of `/v1/models` while it still routes *and still keeps its chain*. Use it sparingly: an unlisted lane is invisible to everything that reads the catalogue, including ferry's own `host-reset.sh` verifier, which will report it as not served while calls to it keep succeeding. `super-flash` — the compaction/title/summary lane `ferry opencode` points those agents at — is a real and *advertised* `model_name`, so clients can select the same inexpensive lane through `small_model`.

**Add models with Claude Code.** This repo bundles two skills — [`add-fallback-orchestrator`](../.claude/skills/add-fallback-orchestrator/SKILL.md) and [`add-worker-model`](../.claude/skills/add-worker-model/SKILL.md) — that walk Claude through editing your `litellm.yaml` correctly: the strict-failover-chain vs. load-balanced-pool distinction, the independent-capacity rule for fallbacks, and the per-project-quota gotcha **plus the Google ToS line a worker-key pool must not cross**. Just ask Claude Code to "add a fallback orchestrator" or "add another worker key."

## The opencode goal-plugin install internals

`plugin` is *appended* to, never replaced — the goal plugin, [`opencode-goal-pro-max-complete-plugin`](https://github.com/sblattj/opencode-goal-pro-max-complete-plugin), is added if it isn't already there. On OpenCode 1.x it is added in exactly this form:

```
opencode-goal-pro-max-complete-plugin@https://github.com/sblattj/opencode-goal-pro-max-complete-plugin/archive/refs/tags/v1.5.3.tar.gz
```

On OpenCode 2 it is the npm registry form of the same pin, `opencode-goal-pro-max-complete-plugin@1.5.3`.

**OpenCode 1.x and 2.x.** Ferry reads the major version from `opencode --version` and picks the spec and the install command together. Each major rejects the other's command.

| | OpenCode 1.x | OpenCode 2.x |
|---|---|---|
| Spec in `opencode.json` | the tarball form above | `opencode-goal-pro-max-complete-plugin@1.5.3` |
| Pre-install | `opencode plugin '<spec>' --global` | `opencode plugin add '<spec>'` |
| Package cache | `~/.cache/opencode/packages/<spec>/` | `~/.cache/opencode/npm/<spec>/<timestamp>/` |
| Sidebar entry | `tui.json` | `cli.json`, filled from `tui.json` once |

- `opencode plugin add` takes a registry or Git package and refuses a tarball URL, which is why 2.x gets the registry form. 1.x keeps the tarball because both majors honour npm's `min-release-age` for a registry package, and that would hold back a new plugin pin. On 2.x with that setting, a pin younger than the limit fails to install, and ferry prints the error.
- With no `opencode` on `PATH`, or a version that can't be read, ferry writes the 1.x form. OpenCode 2.2.5 loads it from a config too. The next `ferry opencode` run after an upgrade or a downgrade moves the entry to the right form.
- OpenCode 2 copies `tui.json` into `~/.config/opencode/cli.json` on its first start without a `cli.json`, and doesn't read `tui.json` after that. When a `cli.json` exists and doesn't list the plugin, or lists it as a tarball URL, ferry leaves the file alone and prints the entry to add or replace. The tarball entry can get there from a `tui.json` written by ferry v1.56.1 or earlier, and the panel can't load from it. Only the sidebar panel depends on it.

**The plugin was renamed.** Through v0.11.0 it lived at `sblattj/OpenCode-goal-plugin` under the npm name `opencode-goal-plugin`, and every ferry up to v1.43.0 wrote `opencode-goal-plugin@https://github.com/sblattj/OpenCode-goal-plugin/archive/refs/tags/v0.11.0.tar.gz`. That repository is gone (its API and tarball URLs return 404), so that spec can no longer install. The plugin continues as `sblattj/opencode-goal-pro-max-complete-plugin` (same `exports` shape, `engines.opencode ">=1.17.15 <3"` since v1.1.0 added OpenCode 2), and ferry pins its `v1.5.3` tag. The old spellings are still recognised, so a run migrates them, and cleanup still removes them.

**A local install wins.** If a `plugin` array already holds a local path or `file://` URL that *is* the goal plugin, ferry writes **no** remote spec into that file. That means a path with a segment named `opencode-goal-pro-max-complete-plugin` or `opencode-goal-plugin`, with or without a file extension, and not ferry's own managed copy. Examples are the pro-max installer's `file:///Users/<you>/.local/share/opencode-goal-pro-max-complete-plugin`, a dev checkout's `…/opencode-goal-pro-max-complete-plugin/dist/goal-plugin.js`, or a pre-rename fork under `…/opencode-goal-plugin/`. Every remote goal spec already in that file is removed, and its cache directory is purged. In `tui.json` the managed-copy entry is dropped as well. When `opencode.json` is the file satisfied this way, the pre-install and the TUI-copy refresh are skipped and the run prints `Plugin: provided by <that entry>`. The skill is still copied when that install is the pinned package itself (the nearest `package.json` names `opencode-goal-pro-max-complete-plugin`), and skipped for a fork under any other name. A neighbouring directory such as `…/opencode-goal-pro-max-complete-plugin-extras/` does not count. Before this rule, ferry kept the remote spec next to a fork path, so opencode loaded the plugin twice. After the rename, that remote spec was a dead one that failed silently on every start.

**On 1.x the spelling is the whole feature.** On opencode 1.18.29 a bare `github:owner/repo#tag` spec (which is what ferry ≤ v1.29.4 wrote) *installs to disk and then never loads*: npm-package-arg returns no name for it, so `Npm.add` throws after a perfectly successful reify, the entry is dropped, and **nothing is logged anywhere** — the package cache fills up and the plugin has never once run. Prefixing the package name fixes that. On top of it, any *git* spec whose `package.json` declares a `build`/`prepack` script dies inside opencode's bundled installer (`git dep preparation failed`), so the pinned form is a **remote tarball**, which is fetched by a code path that never runs that step at all.

Everything around that entry follows from it:

- **Migration.** Every earlier spelling ferry (or you) could have written — bare npm name, `@prevalentware/…`, `github:…`, `github:…#ref`, a `git+https://` URL, a plain or name-prefixed tarball URL, the `["pkg", {opts}]` tuple form (options preserved) — is rewritten to the canonical spec on every run and de-duplicated to a single entry. That covers the old `sblattj/OpenCode-goal-plugin` repo's specs as well as the new repo's. A local filesystem path to the plugin is left alone and replaces the remote spec (see *A local install wins* above).
- **`tui.json`.** The plugin ships two halves, and opencode reads TUI plugins **only** from `~/.config/opencode/tui.json` — never from `opencode.json`'s `plugin` array. The entry written there is **not** the tarball spec but a `file://` URL to a ferry-managed copy of the installed package at `${XDG_DATA_HOME:-~/.local/share}/ferry/opencode-goal-plugin`, refreshed from opencode's cache after the pre-install and marked with a `.ferry-goal-plugin` file (spec, tag, package name). The directory kept its pre-rename name; the marker and the copy's `package.json` record which package it holds, and a copy of the old 0.11.0 package is replaced with 1.5.3 on the next install run. The reason is a third opencode defect: its cache directory *is* the spec string, so the tarball form lives under `packages/opencode-goal-pro-max-complete-plugin@https:/github.com/…`, and Bun's runtime plugin runner splits any module path at the first `:` into `namespace:path` — the hook opencode uses to hand a TUI plugin its shared `solid-js` never sees the file, and the TUI half dies with `Cannot find package 'solid-js'`. The only trace is in the TUI's own console overlay (`ctrl+p` → "Toggle console"); nothing reaches stderr or `opencode.log`. Every `github:` and `name@https://…` spec has that colon; a plain path does not. The file is created with `"$schema": "https://opencode.ai/tui.json"` if absent, any previous one is snapshotted, every other key is left alone, and a `file://`/path entry without ferry's marker is treated as your own fork and left in place. **The two halves must move together:** since plugin v0.11.0 they share a `metadata.goal` payload version (`v: 2`), and a 0.10.x panel reading a v2 payload silently drops the turns stat. Ferry writes both from the same pinned copy in one run, so its own pair cannot skew — a fork left standing here while the server half advances can. Use `--tui-config PATH` to point it elsewhere or `--no-tui-config` to skip it. A `--config` outside `~/.config/opencode` (the ferry lane profiles) never gets one.
- **Cache hygiene.** The spec string *is* opencode's cache key (`~/.cache/opencode/packages/<spec>`), and opencode never invalidates it — no TTL, no version check. Ferry removes the per-spec directory of every entry it just migrated away from, plus the known-dead ones, and removes the canonical directory itself when it holds an *interrupted* install (an empty `node_modules/opencode-goal-pro-max-complete-plugin` is treated as installed forever). The old repo's `v0.11.0` directory is on the known-dead list, so it is removed even when no config names it any more. Only directories carrying one of the two package names are ever touched; `--keep-cache` opts out.
- **Pre-install.** Writing a spec installs nothing, and a failure at opencode's next start is invisible. So after writing, ferry runs `opencode plugin '<spec>' --global` (2.x: `opencode plugin add '<spec>'`) in a throwaway config sandbox (real package cache, 120 s cap), then verifies the cached `package.json` version and both `dist/goal-plugin.js` and `dist/goal-tui.js`, and refreshes the TUI copy under `~/.local/share/ferry` from it. Success prints the installed version and the copy's path; failure prints a warning with the real error and **still exits 0** — the config is correct either way, and an offline laptop shouldn't fail a bootstrap. `--no-install` skips it.
- **Skill.** Alongside the plugin, `ferry opencode` copies an OpenCode skill, `using-the-goal-plugin`, to `~/.config/opencode/skill/using-the-goal-plugin/SKILL.md` — the same run, the same singular `skill/` path the `spawning-subagents` guardrail already uses. It teaches the model what the plugin's injected turn mechanics never explain: how to size and decompose a plan, work it under the Claim → Evidence → Verdict rule, finish with the exact `[goal:evidence]`/`[goal:complete]` grammar, respect budgets and pauses, and treat a `/goal` control turn as read-only. The copy is refreshed from the repo's `opencode/skills/using-the-goal-plugin/SKILL.md` on every run that writes this entry — `--no-default` and a pre-existing local fork of the plugin leave the entry alone and skip the skill with it, while a local install of the pinned package itself still gets it — so an edit there reaches an already-wired host on the next `ferry opencode`. The destination is ferry's, not yours: a hand-edited copy there is overwritten rather than merged, so customise the repo file (or fork it under a different skill name) instead. `ferry install` and `host-reset.sh` install it as well (the latter unconditionally, for the host running a local fork), and on a client, which has no checkout, a direct `ferry opencode` says so instead of going silent — the client's copy rides in `client-bootstrap.sh`'s default scope. The three scripts that drive the takeover run `ferry opencode` once per config target and pass `FERRY_GOAL_SKILL_QUIET=1`, which silences that one report line (never the copy) because they report the skill themselves, once per run.

Ferry also merges a top-level `command.goal` entry into the config (never overwriting one you wrote) so the plugin's `/goal` slash command actually appears.

Verify an install at any time:

```bash
find "${XDG_CACHE_HOME:-$HOME/.cache}/opencode" \
  -path '*/node_modules/opencode-goal-pro-max-complete-plugin/package.json' -exec grep -m1 '"version"' {} +
```

`find`, not a glob: a spec's slashes become directories, so the tarball form lands eight levels down at `packages/opencode-goal-pro-max-complete-plugin@https:/github.com/sblattj/opencode-goal-pro-max-complete-plugin/archive/refs/tags/v1.5.3.tar.gz/` — a single-level `packages/*goal*plugin*/…` pattern matches only the older `github:`-shaped directories and reports a healthy install as missing.

And the TUI half, which loads from ferry's copy rather than the cache:

```bash
cat ~/.local/share/ferry/opencode-goal-plugin/.ferry-goal-plugin      # spec, tag, package name
grep -m1 '"version"' ~/.local/share/ferry/opencode-goal-plugin/package.json
```

And the skill, discovered like any other OpenCode skill rather than read off disk:

```bash
opencode debug skill > /tmp/oc-skills.json   # a pipe truncates at 64 KiB
python3 -c 'import json;print([s["location"] for s in json.load(open("/tmp/oc-skills.json")) if s["name"]=="using-the-goal-plugin"])'
```

prints the installed path; before v1.32.0 it prints `[]`.

Then, in a terminal wider than 120 columns, `ctrl+p` → **Plugins** lists an *External* entry for the goal plugin at that path, and `/goal <objective>` puts a **Goal** panel in the sidebar under LSP.

## The cline takeover internals

**Cline is wired through its files, not VS Code settings.** As of v4.1.21 the Cline extension (`saoudrizwan.claude-dev`) keeps *all* provider config in plain JSON under `~/.cline/` — `data/globalState.json` for extension state, `data/secrets.json` (mode 0600) for credentials, and `data/settings/providers.json` as the SDK-shared mirror. There is no settings import/export (that is Roo Code) and no `cline.*` VS Code settings; the only environment variables relocate the data directory: `CLINE_DIR` names the root (files under `<root>/data/`) and `CLINE_DATA_DIR` names the data directory itself (npm `cline` 3.0.67, `@cline/shared` `dist/storage/index.js`). `ferry cline` follows both the same way, and `--data-dir DIR` names the root. Before v1.52.0 ferry wrote `$CLINE_DATA_DIR/data/...`, one level deeper than the CLI reads. That file-backed surface is exactly why ferry can wire Cline the way it wires opencode: `ferry cline` merges ferry's keys into all three files around everything Cline already wrote, snapshots each to `<file>.<UTCtimestamp>.ferry.bak` before the first modify of a run (pruned to the last 10), and records `~/.config/ferry/cline.json` so reset and cleanup can find their way back.

**The provider id duality is the #1 trap.** The same setting is spelled two ways in Cline's own stores: extension state (`globalState.json`) uses `"openai"` for what the UI calls OpenAI Compatible, while `providers.json` uses `"openai-compatible"`. Write only one spelling and the other store still points wherever it pointed before. `ferry cline` writes both, every time.

**Writing `providers.json` alone is silently ignored.** On a fresh install `actModeApiProvider` defaults to `"openrouter"` when absent from `globalState.json`, and Cline consults that key *before* it ever looks at the SDK-shared mirror — so a hand-rolled recipe that only fills in `providers.json` produces a Cline that keeps talking to OpenRouter while looking, in one of its two stores, perfectly ferry-configured. Hence the otherwise-redundant-looking `actModeApiProvider`/`planModeApiProvider` lines in the [example config](../client-config-example.json): `globalState.json` is not optional, it is the file that selects the provider.

**The key is written even when ferry ignores it.** Cline only sends an `Authorization` header when a key exists — older builds sent a literal `Bearer noop`, current builds send nothing — and ferry's front door is happy either way, but the cleanest contract is a real non-empty key in `secrets.json` under `openAiApiKey`, mode 0600 on that file (created 0600; an already-stricter mode is preserved). A keyless LAN writes the same `"local"` placeholder every other client holds. The key resolves exactly like `ferry claude`'s: `--key`, else the client profile's `api_key` (the v1.39.0 per-device key an enrolled bootstrap minted), else its `master_key` — and `~/.config/ferry/cline.json` records a device key as `api_key`, never mislabeled as the master.

**Cleanup restores or strips, never deletes.** `client-cleanup.sh` works per file: if `.ferry.bak` snapshots exist, the newest snapshot's content is restored and the rest deleted; if none survive, the ferry-written keys are stripped surgically — the act/plan/model/base URL/header keys (and `welcomeViewCompleted`) only while `openAiBaseUrl` still points at the recorded host, the `openAiApiKey` only when it matches the recorded key, the `openai-compatible` provider entry only when its base URL matches. `~/.cline` itself is never removed: your chat history and checkpoints live there and are not ferry's to delete.

**The fleet header is baked, not templated.** opencode's config is evaluated by opencode, so ferry can write a live placeholder — `X-Ferry-Fleet: {env:FERRY_FLEET}` — that resolves per launch. Cline's config is a static JSON file read by a VS Code extension that never expands it, so `ferry cline` writes `X-Ferry-Fleet` into `openAiHeaders` **only when `$FERRY_FLEET` is set at the moment it runs**, baking the value in. Changing fleets means re-running `ferry cline` (or editing the header by hand) — `ferry fleet use` on the host does not reach into a client's static file. A client that bakes in a non-domestic fleet gets a 403 on every request, so on a client leave `$FERRY_FLEET` unset or set it to `domestic`.

**Close VS Code first.** The extension caches its config in memory and writes it back out, so files edited under a running VS Code can be silently overwritten from memory the moment it exits or saves settings. `ferry cline` detects a running VS Code (`pgrep -f "Visual Studio Code"`), warns, and continues — the files are still correct if nothing in the extension rewrites them, but the warning is the contract. Relatedly, a machine with no VS Code yet is a supported target, not an error: pre-seeding `~/.cline` before the first launch means Cline comes up already pointed at ferry, and the one-time marketplace hint (`code --install-extension saoudrizwan.claude-dev`) is printed as a note.

## Codex wiring

**Codex is wired with `-c` overrides in shell functions, not config files.** `ferry codex` writes a marker block (`# >>> ferry codex profiles >>>` … `# <<< ferry codex profiles <<<`) into `~/.zshrc` defining `codex-ferry` (lane `heavy`) and `codex-ferry-flash` (`flash`). Each runs the `codex` binary with `-c model_provider=ferry` plus a `model_providers.ferry` table (`base_url=http://HOST:PORT/v1`, `wire_api="responses"`, `env_key="FERRY_CODEX_KEY"`, `http_headers` carrying `X-Ferry-Client` and, when `$FERRY_FLEET` is set at run time, `X-Ferry-Fleet`) and `-c model="<lane>"`; your own arguments come last so `-m other-lane` wins. Host and port are baked at install time so the wrappers work with ferry down; the client name and the key are looked up at each launch (see [Claude Code wiring](#claude-code-wiring--the-chatgpt-bridge)); re-running `ferry codex` replaces the block in place (see [the marked blocks in `~/.zshrc`](#the-marked-blocks-in-zshrc)). The only other file is the record `~/.config/ferry/codex.json` (mode 0600; host, port, base URL, lane map, and the key under `api_key` for a device key or `master_key` otherwise, never mislabeled).

**Why overrides and not a profile or `CODEX_HOME`.** Codex 0.158 rejects legacy `[profiles.*]`; the new-style profile is a `<name>.config.toml` file inside `~/.codex`, which ferry never writes; and a separate `CODEX_HOME` loses the ChatGPT login, history and sessions. `-c` touches nothing. The key rides in the `FERRY_CODEX_KEY` env var (config `env_key`), so it stays out of `ps`.

**Subagent model names come from a catalog override plus an instruction override.** Codex validates `spawn_agent`'s `model` argument CLIENT-SIDE against its own model catalog, even under a custom provider, so ferry's tier names are rejected ("Unknown model `medium`") unless they are in that catalog, and Codex's own AGENTS.md steers it to OpenAI slugs (`gpt-6.1-sol`, `gpt-6-astra`...) that ferry answers with HTTP 400. `ferry codex` therefore writes `~/.config/ferry/codex-catalog.json` (0644, no secrets) with four entries in order `heavy`, `medium`, `light`, `super-light`, copied from the newest *listed* `gpt-<version>-<family>` model in `${CODEX_HOME:-~/.codex}/models_cache.json` (astra, sol, luna, luna; versions compare numerically, so 6.10 beats 6.9; the cache is only read) with a minimal embedded fallback when the cache or a family is missing, and each wrapper passes `-c model_catalog_json=...` plus `-c developer_instructions="FERRY ROUTING: ..."`, which tells Codex to pass the tier name itself as the `spawn_agent` model. `light` / `super-light` resolve to `flash` / `super-flash` at the front door (`LANE_ALIASES`). The wrappers also pass `model_reasoning_effort="high"` and every catalog entry sets `default_reasoning_level` and `multi_agent_reasoning_effort` to `high`, so the parent and spawned subagents run at high effort instead of the copied OpenAI default. Like every override it is per-launch and lives in `~/.zshrc`, not in `~/.codex`.

**The lane must serve `/v1/responses`.** Codex 0.158+ only speaks the Responses API (`wire_api="chat"` is removed and config load fails on it) and appends `/responses` to the base URL, which is why the base URL carries `/v1`. The ferry front door serves `/v1/responses`; a lane behind it that cannot is a lane Codex cannot use. An unknown lane name only makes Codex print a non-fatal "Model metadata for `X` not found" warning; the request is still sent. Codex's `/goal` works through the wrappers (it is a TUI feature of the Codex session).

**Never touched:** `~/.codex` (config.toml, auth.json, history, sessions), `CODEX_HOME`, and bare `codex` (no function shadows it). Cleanup (`client-cleanup.sh`) strips only the marker block from `~/.zshrc` and removes `codex.json` and `codex-catalog.json` with the rest of `~/.config/ferry`; `host-reset.sh` re-bakes the block with `ferry codex --wrappers` at `127.0.0.1`, like claude.

## Prime Agent wiring

**Prime Agent (`PrimeIntellect-ai/prime-agent`) keeps custom providers in `<agent dir>/models.json`** — default `~/.prime/agent`, relocated by `$PRIME_AGENT_CODING_AGENT_DIR` (or `ferry prime --agent-dir`). `ferry prime` adds one provider, `providers.ferry`: `api: "openai-completions"`, `baseUrl: http://HOST:PORT/v1` (Prime Agent appends `/chat/completions`), `apiKey` plus `authHeader: true` (so it sends `Authorization: Bearer`), `headers` with `X-Ferry-Client` (and `X-Ferry-Fleet` when set, baked at run time), a `compat` block pinning the plain OpenAI dialect (no `store`, no developer role, `max_tokens`) so a LiteLLM-fronted local lane accepts the request, and every served lane as a model (the `GET /v1/models` catalogue when reachable, else the fixed lane set). The file is `{"providers": {...}}` and is JSONC, so users keep comments in it.

**The edit is text-surgical, not a JSON round trip.** The `ferry` member is replaced in place or appended to `providers`; comments, trailing commas, other providers and formatting survive byte for byte. The result is re-parsed and compared with the original before writing, and a file that cannot be parsed or edited safely is left untouched (the snippet to add by hand is printed, exit 1). `models.json` is written mode 0600 (it holds the key) and snapshotted to `models.json.<UTC>.ferry.bak` only when its content actually changes (`--keep N`, default 10); a device key replacing a master key redacts the master in those snapshots. The record is `~/.config/ferry/prime.json`.

**Never touched:** the rest of `~/.prime` (sessions, login) and `settings.json` (ferry does not set a default provider; it prints `prime-agent --provider ferry --model heavy` instead). Cleanup restores the newest `.ferry.bak` snapshot and deletes the rest, then runs a guarded text-surgical strip of `providers.ferry` (only while its `baseUrl` is the recorded ferry host, or, with no record, while it carries the `X-Ferry-Client` header); `models.json` itself is never deleted.

**Verified end to end against prime-agent 0.9.8.** `ferry prime` on a host, then `prime-agent --provider ferry --model heavy -p ...`, answered a plain prompt and completed a tool-using task (a Python call that wrote a file); `--model flash` answered too, and every request reached the front door as `POST /v1/chat/completions` with a 200. Still unknown: whether a running prime-agent daemon re-reads `models.json` without a restart, so restart it after re-running `ferry prime`.

## Agentic coding CLI wiring

**One registry, one helper, fourteen modules.** `lib/ferry-agents.zsh` holds `FERRY_AGENT_CLIENTS` (command name and binary per client), `ferry agents`, and the shared machinery every `lib/ferry-<client>.zsh` calls: `_agent_main` parses the common flags (`--host --port --key --model --keep --unwire --dry-run`), `_agent_resolve` reads `client.json`, picks the device or master key and asks the host which lanes it serves (an unreachable host is a warning, and the `--model` lane is kept whole), and the `FERRY_AGENT_PY` preamble gives each module's embedded Python the same few verbs: `wrapper()` writes a ferry-managed `~/.local/bin/<client>-ferry`, `write_owned()` writes a ferry-owned config, `json_member_set()` adds one member to a file of yours, and `save_record()` writes `~/.config/ferry/<client>.json`. The key goes once into `~/.config/ferry/agents.key` (0600), and wrappers read it at run time, so it is never in argv, never in a wrapper and never in a client config.

**Unwire is driven by the record, not by guesses.** The record lists every created file with its sha256 and every member added to a user file. `--unwire` deletes a created file only while its hash still matches (a wrapper you edited stays, with a note), removes only the members ferry added, and refuses to replace a file at a wrapper path that ferry did not write. `client-cleanup.sh` calls `ferry <client> --unwire` for every client with a record and has a Python fallback for when the `ferry` CLI is already gone.

**Least-invasive door per client.** The research for each client was read from its own source and is cited `file:LINE` in the header of its module; the door each one got:

| Client | Door | Research |
|---|---|---|
| Pi | one `ferry` provider inserted as text into `models.json` (Pi has no flag for another file; `PI_CODING_AGENT_DIR` relocates everything), key via an `apiKey: "!cat <keyfile>"` command | `lib/ferry-pi.zsh` |
| oh-my-pi | its own `models.yml` is YAML and has no override flag, so a ferry-owned extension calls `registerProvider("ferry", ...)` and the wrapper loads it with `-e` | `lib/ferry-omp.zsh` |
| Gemini CLI | env only: `GOOGLE_GEMINI_BASE_URL`, `GEMINI_API_KEY`, `GEMINI_CLI_CUSTOM_HEADERS`, plus a ferry-owned system settings file that selects API-key auth | `lib/ferry-gemini.zsh` |
| Qwen Code | `QWEN_CODE_SYSTEM_SETTINGS_PATH` to a ferry-owned settings file listing every lane with `customHeaders` | `lib/ferry-qwen.zsh` |
| OpenHands | `OPENHANDS_PERSISTENCE_DIR` to a ferry-owned dir and `--override-with-envs`; headers only come from the settings file | `lib/ferry-openhands.zsh` |
| Open Interpreter | the current Rust `interpreter` is a Codex fork, so `-c model_providers.ferry...` overrides with `wire_api="chat"` and `env_key` | `lib/ferry-interpreter.zsh` |
| Goose | `GOOSE_PROVIDER=openai`, `OPENAI_BASE_URL`, `OPENAI_CUSTOM_HEADERS` | `lib/ferry-goose.zsh` |
| Aider | `--openai-api-base`, `--model openai/<lane>`, and ferry-owned `--model-settings-file` / `--model-metadata-file` carrying `extra_headers` | `lib/ferry-aider.zsh` |
| Codewhale | `CODEWHALE_CONFIG_PATH` to a ferry-owned `config.toml` (`allow_insecure_http` for LAN HTTP) | `lib/ferry-codewhale.zsh` |
| Reasonix | `REASONIX_HOME` to a ferry-owned home with `config.toml` and a 0600 `.env` | `lib/ferry-reasonix.zsh` |
| Crush | `CRUSH_GLOBAL_DATA` to a ferry-owned dir with `crush.json` | `lib/ferry-crush.zsh` |
| Kilo Code | `KILO_CONFIG` to a ferry-owned `kilo.json`; `--global` also merges a provider into `~/.config/kilo/kilo.json` | `lib/ferry-kilo.zsh` |
| Kimi Code CLI | `KIMI_CODE_HOME` to a ferry-owned home (the Python `kimi-cli` is archived and only prints a notice) | `lib/ferry-kimi.zsh` |
| GitHub Copilot CLI | BYOK env `COPILOT_PROVIDER_BASE_URL` / `_API_KEY` / `_HEADERS` / `COPILOT_MODEL`; the client ships as a binary, so the citations are its help text and changelog | `lib/ferry-copilot.zsh` |

**Bootstrap default differs from Cline and Codex.** Those two are wired even before they are installed. The agent CLIs are wired only when their binary is on `PATH` at bootstrap time (or with `--with-<client>`), so a bootstrap does not drop fourteen wrappers for tools you do not use. `client-reset.sh` re-applies a client only when `client.json` says `<client>_mode: full`.

**Testing.** `lib/ferry-agents.test.py` pins the registry contract (every client answers `ferry <client> --help`, the bootstrap's copy of the list equals the CLI's, reset and cleanup read `ferry agents --list`) and the helper (key file mode, idempotent re-wire, unwire restoring a user file byte for byte, dry run). Each `lib/ferry-<client>.test.py` wires into a throwaway `$HOME`, then runs the real client binary through its wrapper against a stub endpoint and asserts the request path, the bearer and `X-Ferry-Client`. A client binary not on `PATH` is found through `FERRY_E2E_BIN_<CLIENT>`, else that e2e test skips.

## Fleets — configuration detail

The route template provisions the domestic fleet only. Its commented
`international.medium` guidance uses Z.ai `glm-5.3` with thinking enabled at
`high`, then an OpenRouter `z-ai/glm-5.3` fallback at `high`, using the native
`GLM_API_KEY` for the Z.ai route. If you configure a complete international fleet,
its `super-flash` lane must use `openrouter/~google/gemini-flash-latest` at minimal
reasoning with throughput routing and an explicit empty fallback list; this template
does not provision those international lanes.
GLM-5.3 is text-only, so the shared opencode `medium` entry does not advertise
image or PDF input across either fleet, even when domestic Terra could accept it.
The Z.ai coding subscription and the ChatGPT subscription have their own shared
limits; OpenRouter fallback usage is separately billed. These route descriptions
are configuration guidance, not a claim that one lane benchmarks above another.

The commands below use `international` as an example of a second fleet you have configured.

```bash
ferry fleet ls                    # list fleets, primaries, the default, and `keys missing` if unset
ferry fleet show                  # who am I, my resolved fleet, every client's selection
ferry fleet use international     # host only: the host follows `international` from now on
```

One-shot pin on the host, regardless of the sticky selection:
```bash
FERRY_FLEET=international opencode-super
```

**Two things the CLI does not show.** `ferry fleet show` reports the sticky selection recorded on the host, not a `FERRY_FLEET` pin in your shell — on the host the pin still wins for every request it is set on (it becomes the `X-Ferry-Fleet` header), it is just invisible to `show`. On a client the pin is only useful as `domestic`: any other value is a 403. And `ferry opencode` rewrites the ferry provider's `options.headers` map wholesale on every run (`X-Ferry-Client` plus the `{env:FERRY_FLEET}` placeholder), so a header you added there by hand is replaced the next time the takeover runs — put custom headers on a different provider block.

**The domestic US-only guard.** `front/ferry_fleet_guard.py` runs from `_ferry_check_fleet_policy`, which `_ferry_require_route_config` calls at its end, so every `ferry up` mode and `ferry reload` get it before anything is stopped or launched (`ferry reload` leaves the live proxy running on a refusal). It starts from every `model_name` whose prefix before the first `.` is `domestic`, then follows `fallbacks`, `context_window_fallbacks` and `content_policy_fallbacks` (in `router_settings` or `litellm_settings`) and `model_group_alias` to a fixed point; `default_fallbacks` targets count as reachable from every group. So a `domestic.*` lane that falls back into an `international.*` Kimi lane is refused too, and the message shows the path (`domestic.heavy -> fallback -> international.heavy-glm`). Each reachable deployment's `litellm_params.model`, `api_base`, `custom_llm_provider` and `model_info.base_model` is matched case-insensitively against a denylist of Chinese model and provider names (kimi, moonshot, zai, glm, deepseek, qwen, minimax, doubao and more; the list is `DENY_TOKENS` in the module). The match is anchored on the left only, so `glm-5.3` matches and `openai` does not. It runs in zsh, not inside the front, because a front that fails to start falls back to plain `litellm` and would skip the check. Without a Python that has PyYAML ferry refuses rather than skipping the check. Lanes in `international` are never checked unless `domestic` can reach them. Two more layers sit behind the zsh check. The front door runs the same check when it starts and refuses to start on a violation. And a litellm per-deployment hook looks at the deployment a request actually landed on, after routing: it refuses any domestic-lane request, and any request from a client, that reaches a Chinese deployment with HTTP 403. The zsh and startup checks read the route file, so a deployment swapped or added in a running litellm gets past them; the hook does not. `ferry status` on the host also warns when the front-door port is held by a process whose argv lacks `ferry_front.py`, because a bare litellm there has neither the hook nor the client lock.

**The client lock.** Only the host may use a non-domestic fleet. Every other caller resolves to `domestic`: bare lanes ignore the host-wide default and any sticky selection, and a client's `international.*` model name, `X-Ferry-Fleet: international` header or `POST /v1/ferry/fleet` for another fleet is a 403 (`this ferry host locks clients to the domestic fleet; 'international' is host-only`). `ferry fleet use` prints the server's text and a one-line hint and exits 1; `ferry fleet ls` marks non-domestic fleets `(host only)` on a client. A caller is the host only when all of these hold: the request comes from loopback, carries no device key, carries none of `X-Forwarded-For`, `Forwarded`, `X-Real-IP` or any `Tailscale-*` header, and `X-Ferry-Client` is absent or `host`. Anything else is a client. The test is deliberately strict, because a proxy in front of the door (`tailscale serve`, a reverse proxy) makes every remote caller look like loopback.

**Tailscale note.** A client reaching the host through `tailscale serve` (see
[Remote access](../README.md#remote-access-tailscale)) arrives from loopback, but the proxy adds
`X-Forwarded-For` and `Tailscale-*` headers, so the front door treats it as a client and locks it to
`domestic`, whether or not it sends `X-Ferry-Client`. Before the client lock, a client without that header
resolved as `host` and followed the host's fleet; that no longer happens.

## Event tap, schema repair & attribution

The proxy access log records **no model at all** — measured over 13,182 real records — so nothing derived from it can say which deployment served a request. The tap is what supplies that: an ASGI middleware on the inference path reads LiteLLM response attribution headers, observes timing and usage, and appends one NDJSON line per request. It is **off by default**, forwards every message unmodified, and drops rather than ever blocking a response.

It reads a request body once — the same buffered read the fleet rewrite already does — and **patches the tool schemas** a provider is known to reject *without an error*, recording what it found as **`schema_warnings`**. The one rule so far is `array_without_items` → `items: {}`: Gemini function declarations reject an array property with no `items`, and through OpenRouter the request then hangs with **no response headers** until the deployment timeout. That shape took every opencode flash call to a 499 for hours on 2026-09-04 while curl and every other client sailed through, and nothing in the record could say why — the hang was booked against the deployment. Verified live 2026-09-04: with `items: {}` the identical request is served by Gemini directly with zero fallbacks; without it, it falls back. Now the record names the payload *and* says it was repaired:

```bash
jq -c 'select(.schema_warnings != []) | {t, lane, client_ip, schema_warnings}' "$TMPDIR/ferry-logs/ferry-events.ndjson"
# {"t":"…","lane":"domestic.flash","client_ip":"192.168.0.9","schema_warnings":[{"tool":"cdp-toolkit_evaluate_script","path":"args","rule":"array_without_items","fixed":true}]}
```

The patch runs on **every** chat request, not just the Gemini lanes and not just with the tap on: the front cannot know which fallback hop litellm will pick, and `FERRY_EVENTS` is off by default. It touches nothing but `tools[].function.parameters`, only through a named rule, and the schema-repair pass leaves a request with nothing to fix byte-identical; a repair pass that raises sends its input bytes. Separately, when events are enabled, OpenAI chat streams request usage through `stream_options.include_usage=true`. `"fixed": true` marks an entry the registry knew how to repair — a detect-only rule is reported without it. Findings are capped at 20 per request. The registry is `SCHEMA_RULES` (name → description) plus `SCHEMA_FIXES` (name → in-place fix) in [`lib/ferry_events.py`](../lib/ferry_events.py): that pair is where a newly discovered silent rejection gets both its detection and its repair.

One more request-side repair is lane-aware rather than schema-shaped: **Codex's hosted `web_search` tool is dropped from a `/v1/responses` request whose resolved lane — or any fallback hop of it — is served in the Anthropic Messages dialect** (`anthropic/…`). litellm turns that tool into Anthropic's `web_search_20250305` server tool; Kimi K3's Anthropic endpoint then pre-searches on every turn and streams a `server_tool_use` block with no `id`, litellm's stream parser (`llms/anthropic/chat/handler.py`, `chunk_parser`) raises `KeyError: 'id'`, and the SSE ends without `response.completed` — Codex retries five times and exits with *"stream closed before response.completed"*, at any prompt size. Even with an `id`, the same parser would hand the client a `web_search` *function* call it cannot run. Responses-native lanes (`chatgpt/responses/…`) keep the tool, `/v1/chat/completions` is never touched, and each drop is recorded as a `schema_warnings` entry with rule `hosted_search_unsupported_on_messages_backend`. The lane set is read from `litellm.yaml` at startup (`messages_dialect_lanes` in [`front/ferry_front.py`](../front/ferry_front.py)), so a config change needs a front restart to take effect.

With it on, `ferry dash` gains a **Live traffic** panel — every public lane drawn as its chain of hops, the served hop lit green, the hops it walked past lit red with the status code that pushed it on, per-deployment health, and a feed of the last 200 requests — and Grafana gains a **Ferry — Lanes & Fallbacks** dashboard plus three alerts, including `Lane chain exhausted`: *every* deployment in a lane is down at once, which is the outage the old metrics could not name.

Each request shows **First text**, **Total**, **streaming/nonstreaming**, and provider-reported token counts **In / Out / Reasoning**. Hover the metrics for response-start time, cached-input count, and completion status. First text measures the first output text observed at the gateway; reasoning and tool-call-only output do not fabricate a text latency. For nonstreaming responses it measures when the completed text response arrives, not when the provider internally began generating. Total runs through the final response body; interrupted responses are marked **incomplete** and may have partial timing/usage.

**`—` means unknown, not zero.** Older events and providers that omit usage retain unknown values; explicit zero stays zero. Reasoning is a subset of output tokens and is never added to Out. Input follows the wire API: OpenAI input includes cached tokens, while Anthropic input excludes them; cached-input reads are reported separately. The tap passively inspects bounded response fragments to extract timing and numeric usage without persisting response payloads or changing the forwarded bytes. Oversized or unsupported payloads can therefore leave metrics unknown. This observation costs no extra inference calls: OpenAI chat streams request usage on the existing response, and a synchronous LiteLLM adapter hook preserves Anthropic reasoning detail before it is dropped. Anthropic synthetic zero/zero-only usage remains unknown unless the observer has evidence of provider-reported usage, even if the response completes. Deployment median latency and bytes/s now use the measured **total duration**, never LiteLLM's legacy response-header `duration_ms` (which can arrive long before a stream finishes). Bytes/s remains a byte throughput measure, not tokens/s. See the [request metric contract](../observ/CONTRACT.md#request-timing-and-token-fields).

Per-deployment health (`rate_limited` / `quota_exhausted` / `auth_dead` / `unreachable`) is inferred against a classifier table you own: copy [`event-rules.example.json`](../event-rules.example.json) to `~/.config/ferry/event-rules.json` and fill in what your providers actually say. **With no table every failure reads `unknown`** — visible, never silently `healthy`.

## Encrypted drop — crypto detail

**Ferry supplies confidentiality, not delivery.** `drop` writes a blob; you move
it however you like (email, chat, a gist, object storage, a USB stick); `pickup`
reads it. That's a deliberate limit — it keeps ferry free of any account,
credential file, or third-party service, which is the same reason the rest of the
tool is LAN-only.

The blob is AES-256-CBC with PBKDF2 at 600k iterations, plus an **HMAC-SHA256
over the header and the ciphertext**. `pickup` verifies that MAC *before* it
invokes openssl, so a modified blob fails closed without ever entering the
decrypt path. The MAC covers the header because the header names the output file
— authenticating only the ciphertext would leave `name: ../../../.ssh/authorized_keys`
as a write-anywhere primitive. Independently of the crypto, `pickup` reduces that
name to a basename and refuses to write through a symlink.

The header is plain ASCII, so a stray blob is identifiable:

```
FERRYDROP/1
cipher: aes-256-cbc
kdf: pbkdf2
iter: 600000
kind: file
name: brief.md
mac: 685bf67e…
--
U2FsdGVkX1…
```

**The passphrase is the entire security boundary**, so send it by a *different*
channel than the blob. It's generated fresh per drop from openssl's CSPRNG and
printed once; it's never written into the blob, a log, or `client_logs.txt`, and
never passed in argv (`-pass pass:` would expose it to `ps`). Exit codes
distinguish the cases: `3` means the passphrase was wrong *or* the blob was
modified — those are indistinguishable to the verifier and both mean stop.

`drop`/`pickup` need `openssl` on `PATH`. Stock macOS LibreSSL 3.3.6 and OpenSSL 3.x
produce mutually decryptable blobs (verified, including that LibreSSL honours
`-iter` rather than silently ignoring it). Without openssl both commands exit `5`
with an explanation rather than a stack trace.

## Reverse expose — how the bytes move

**How the bytes move.** Two kinds of connection, both **dialled by the client**, so nothing ever connects into it:

- **control** — one long-lived connection carrying `{"op":"register"}`, then one `{"op":"open","id":N}` from the relay for every inbound visitor.
- **data** — one new connection per visitor, opened by the client the moment it sees an `open`.

The relay accepts a public connection, parks the raw socket keyed by id, and sends `open` down control. The client dials back with `{"op":"data","id":N}` on a fresh connection; the relay matches it to the parked socket and splices the two — from then on it just pumps bytes in both directions.

**Lifetime and teardown.** The exposure lives exactly as long as the client does. `ferry expose` `exec`s its tunnel in place rather than running it as a child, so killing the process kills the tunnel outright — nothing lingers behind a dead supervisor. On the relay side, a read that returns empty on the control connection *is* the disconnect signal: the listener and every socket still parked behind it close immediately. And because a laptop can vanish without ever closing anything — lid shut, Wi-Fi gone — the relay sets TCP keepalive on the control connection, so an absent client is eventually reaped instead of leaving a port published for nobody.

**Security.** The token authenticates the client that *registers* — it says nothing about whoever connects to the published port afterward. Expose something with its own auth. Ferry's own ports (the endpoint, dashboard, share server, and friends) are refused as publish targets outright. Published ports bind `0.0.0.0` — the LAN — by default; pass `--bind 127.0.0.1` to `ferry relay` to keep an exposure local to the host only.

**Carrying the token.** The human carries the token from the host (`ferry relay --token` prints it) to the client, so ferry keeps it off command lines. `ferry expose --token -` (and `expose-vnc`, `expose-tmux`) asks for it with terminal echo off, or reads the first line of stdin when that is a pipe; `--token-file PATH` reads a file. With no flag the client uses `FERRY_RELAY_TOKEN`, then `~/.config/ferry/relay-token`, which the client writes (0600) after the relay accepts a registration, and rewrites when an explicitly given token differs, so a rotated host token heals on the next good run. Inside ferry the token travels in the environment, never in a child's argv, because any local user can read argv with `ps`. `--token <value>` still works and prints a warning.

```bash
ferry status    # lists every published port, its client, and when it started
ferry down      # tears down the relay and everything published through it
```

### VNC detail

`ferry expose-vnc` is `ferry expose` with two differences: it reads up to 12
bytes back from `127.0.0.1:<local>` first and refuses to publish anything that
doesn't greet `RFB …` (a dead port never reaches the relay), and it registers
with `"kind": "vnc"` instead of `"tcp"`, so the host can tell a screen from a
plain tunnel. `ferry serve-vnc` reads that same relay state: `/ws/<port>`
bridges a WebSocket to `127.0.0.1:<port>` only for a port the relay currently
lists as `vnc` — a port that isn't published, or is published as plain `tcp`,
is `403`. The first run needs `--fetch` to pull the pinned noVNC 1.7.0 release
(checksum-verified) into `~/.config/ferry/novnc/`.

**Security.** The relay token authenticates the publisher, same as `expose`;
it says nothing about who reaches the screen afterward, so the VNC server's
own password is what gates the screen. The viewer serves plain HTTP on the
LAN like every other ferry port — pass `--bind 127.0.0.1` to `ferry serve-vnc`
to keep it off the LAN entirely.

### tmux detail

`ferry expose-tmux` is `ferry expose <sshd port> --as 8101` with preflights and
a kind tag. It checks that `tmux` is on the client's `PATH` (else: `brew install
tmux`), then picks an sshd. With no flag it probes `127.0.0.1:22` for an `SSH-`
greeting: if Remote Login is on it publishes that sshd (`--system-sshd` insists
on it; `--local PORT` publishes any other sshd already listening, and a refused
connection or a greeting that does not start with `SSH-` is refused before it
reaches the relay). If nothing greets on 22 it runs its own sshd instead
(`--user-sshd` forces that), so **Remote Login, and with it admin rights, is not
required**. It registers with `"kind": "tmux"` and the client's `$USER`; the
relay keeps the user only if it matches `[A-Za-z0-9._-]{1,64}`, so `ferry tmux`
can default the login name. The default public port is `8101` (public ports
below 1024 are refused, so 22 cannot be mirrored); it is not in the relay's
reserved list, so a client may publish there.

**The no-sudo sshd.** `ferry relay` makes a dedicated key on the host the first
time it starts: `~/.config/ferry/tmux_ed25519` (and `.pub`), no passphrase, 0600.
The relay serves the public half to any caller with the token: a
`{"op":"hostkey","token":...}` request is answered with `{"ok":true,"pubkey":
"ssh-ed25519 ..."}` (or `{"ok":false,"error":"bad token"}`). A client in
user-sshd mode fetches it, then keeps its state in `~/.config/ferry/tmux-sshd/`
(0700): a host key made once and reused, so the host's `known_hosts` stays valid;
an `authorized_keys` holding the fetched key plus any `ferry tmux-key` keys, rewritten each run; and a
fresh `sshd_config`, `sshd.pid` and `sshd.log`. It runs `/usr/sbin/sshd -D` as the
ordinary user on a free `127.0.0.1` port picked at runtime, waits for the `SSH-`
greeting, and publishes that port with `"sshd": "user"` in the registration. A
stale sshd from a crashed run (its pid file names a live process whose command
line carries our `sshd_config`) is killed first. The sshd belongs to the tunnel:
`ferry expose` still `exec`s its python, which on SIGINT, SIGTERM or any exit
(registration failure included) stops the sshd too. If the host's relay is older
and closes without answering `hostkey`, the client says to `ferry update` the host
and restart the relay.

`ferry tmux [CLIENT]` (host only) reads the same relay state, selects the
`tmux` entries, and runs `ssh -p <port> -o HostKeyAlias=ferry-tmux-<label> [-i
~/.config/ferry/tmux_ed25519] -t <user>@<addr> 'PATH="<tmux dirs>:$PATH"; command -v tmux ... || exit 127;
exec tmux new-session -A -s <session>'`. `-i` is added only when the key exists,
and `IdentitiesOnly` is deliberately not, so a system sshd is still offered the
user's own keys. `HostKeyAlias` stops `known_hosts` collisions when a port is
reused by a different laptop; for a user-sshd entry it becomes
`ferry-tmux-<label>-user`, because that sshd's host key differs from the system
sshd's on the same laptop and sharing one alias would trip ssh's "REMOTE HOST
IDENTIFICATION HAS CHANGED". The remote `PATH` prefix is there because
non-interactive ssh on macOS gets only `/usr/bin:/bin:/usr/sbin:/sbin`, and a login shell
does not help when Homebrew's shellenv lives in `.zshrc`. It searches a per-user Homebrew
first (`$HOME/homebrew/bin`, `$HOME/.homebrew/bin`, common on managed Macs without admin
rights), then `$HOME/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`, MacPorts and Nix.
When tmux is in none of them the client prints `ferry: tmux is not installed on this
client` and exits 127, instead of a bare `command not found`. `<addr>` is `127.0.0.1`
when the relay listens on every interface or on loopback, else its first bind address. `--print` shows the command
without running it; `--list` shows the published clients.

`--dir PATH` appends `-c <PATH>` so a new session starts there; tmux ignores `-c` when
`-A` attaches to an existing session. `PATH` is a client path: a leading `~` or `~/...`
becomes `"$HOME"` / `"$HOME"/<quoted rest>` for the remote shell to expand, anything
else is `shlex.quote`d, `~otheruser` and empty/newline/CR/NUL values are rejected.
An unquoted `--dir ~/x` arrives already expanded to the HOST's home; when the client login
differs from the host's, a path under the host's `$HOME` is mapped back to `~/...` with a
note on stderr.
Without `--dir` the remote command is unchanged.

**Security.** The relay token authenticates the publisher only. Who gets a
shell is decided by the client's sshd, and ssh encrypts the session end to end.
The no-sudo sshd is narrow by construction: it listens on `127.0.0.1` only (the
relay's data connections are the only way in), allows public-key auth only
(password and keyboard-interactive off, no PAM), accepts only the host's ferry
key (plus keys you added with `ferry tmux-key`) and only as the user who ran it (`PermitRootLogin no`), and has TCP
forwarding, X11 forwarding and tunnels off. `StrictModes no` is set because the
authorized keys live under the user's own config directory rather than a
sshd-owned path. Anyone on the host's LAN can reach the published port
(`--bind 127.0.0.1` on `ferry relay` keeps it host-local) but still has to
present the host's private key, which never leaves the host, or one of the keys
you trusted on that laptop.

**Phone keys (`ferry tmux-key`).** Client-local by design: the host never
distributes keys, so trusting a phone is a decision made on the laptop whose shell
it opens. `add` takes a public key as a file, `-` for stdin, or the words of the
line. It accepts exactly one key of a known type (`ssh-ed25519`, `ecdsa-sha2-*`,
`ssh-rsa`, and the `sk-` security-key types), checks that the base64 body decodes
and names the same type, and refuses anything else: a private key, an options
prefix such as `command="..."`, two keys at once. The store,
`~/.config/ferry/tmux-keys` (0600, written atomically), holds one
`<type> <body> ferry-tmux-key:<name>` line per key; the name defaults to the key's
comment, and `--name` sets it. Adding the same key again is a no-op whatever
name you pass; a name that already belongs to another key is refused. Every add
and revoke rewrites the running no-sudo sshd's `authorized_keys` (the host key,
then the store), and sshd reads that file on each login, so the change applies
with no restart; `_tmux_user_sshd_start` writes the same render at every start.
`--system` also appends the marked line to `~/.ssh/authorized_keys` (made 0600
if new) for a laptop on the system sshd. It skips a key already present there
with the marker, leaves a line you wrote for the same key alone, and `revoke`
deletes only marked lines whose key matches, reporting any unmarked copy it
left. `list` shows name, SHA256 fingerprint and which sshd trusts each key.

**Which address phones get (`ferry advertise`).** `auto` (the default) is the
LAN address ferry already prints. `lan` is the first private (RFC 1918) IPv4 on
an interface that is not ZeroTier, a bridge, `vmnet` or `utun`. `zerotier` is the
IPv4 on a `zt*` interface (Linux) or a `feth<N>` one (macOS's ZeroTier driver);
`FERRY_ZT_IFACE` names a different one. A literal IPv4 is used as is, and
`0.0.0.0` is refused because nobody can dial it. The order is `--advertise`, then
`FERRY_ADVERTISE`, then `~/.config/ferry/advertise`, then `auto`. A choice that
does not resolve prints the reason and no ssh line, and never falls back to
another network. `ferry status` prints one `ssh -p <port> <user>@<ip>` line per
tmux client when the relay binds every interface or binds that IP, and otherwise
names the bind that excludes it. The user is shown as `<user>` if the relay did
not record a safe one.

**Several bind addresses.** `ferry relay --bind a,b` resolves each item (`lan`,
`zerotier`, an IPv4), drops duplicates, and collapses to `0.0.0.0` if that is in
the list. An item that does not resolve right now is skipped with a warning; if
none resolve, the relay refuses to start, and a word that is not an address is
refused outright and not remembered. The spec (not the resolved IPs) is saved to
`~/.config/ferry/relay-bind`, so `--bind zerotier` follows a changed ZeroTier
address on the next start; `--bind default` deletes it. Each registration opens
one listener per address, skips one that cannot bind, and fails only if none
bind. The relay state keeps `bind` (the first address, for older readers) and
`binds` (all of them).

## What `ferry install` leaves out

`litellm[proxy]` pulls in six packages ferry never loads. They are about half the install (109 packages and 224 MB without them, 115 and 435 MB with), so both installers pass `front/litellm-overrides.txt` to uv, which skips them.

| Left out | What needs it | Without it |
|---|---|---|
| `polars`, `polars-runtime-32` | the `cloudzero`, `focus`, `mavvrik` and `vantage` billing exports | the export fails |
| `soundfile`, `numpy` | the length of an uploaded audio file | audio lanes answer, but a cost priced by audio length may not be counted |
| `granian` | litellm's `--run_granian` server | ferry runs uvicorn, so nothing |
| `pyroscope-io` | `LITELLM_ENABLE_PYROSCOPE=true` | no profiling |

If your setup uses a billing export, an audio lane or Pyroscope, the front door writes a `[front]` line to the proxy log at start with the command that adds the package. Run that command again after each `ferry install`, which puts the small set back. When ferry runs plain litellm instead of the front door, there is no such line.

An existing host keeps its full install until you run `ferry install` or `host-bootstrap.sh` again.

## Fewer front door workers

The front door runs 4 worker processes. `FERRY_WORKERS=2` in `~/.config/ferry/secrets.env`, then `ferry reload`, about halves its memory. The price is a later first word when many streams run at once, and pauses inside an answer at 32.

Measured with a local stand-in for the provider, 4 rounds of each setting in turns. The wait is what ferry adds before the first word, 95th percentile, median of the rounds:

| | 4 workers | 2 workers |
|---|---|---|
| Memory, idle | 1,270 MB | 670 MB |
| Memory, after 32 streams | 1,520 MB | 820 MB |
| First word, 8 streams at once | 16 ms | 34 ms |
| First word, 16 streams at once | 33 ms | 81 ms |
| First word, 32 streams at once | 47 ms | 107 ms |

Every stream finished in both settings, and later words came at about the same pace up to 16 streams. At 32 streams they also pause: the slowest 1% came about 180 ms late with 2 workers and 8 ms with 4. At 4 streams 2 workers did not wait longer. The Mac was busy with other work during the runs, so read the numbers as a comparison, not as the best ferry can do. 4 stays the default because the wait got longer; 2 suits a host with little memory and few clients.

## Local model known issues

Since v1.55.0 `local-orch` and `local-sub` share one Inkling-2-Mini server, so the local stack keeps ~16GB of weights resident (peak ~22GB for the Inkling server at ~56 tok/s decode with draft block size 5). The older measurements below were taken on the previous Qwen and Nemotron lanes.

**Known issue on the former `local-orch` (Qwen) lane (measured 2026-08-25):** deep-context **streaming** requests can die mid-prefill. The mlx-vlm server raises `RuntimeError: There is no Stream(gpu, 1) in current thread` (observed ~40s into a ~44k-token prefill), litellm surfaces it as `MidStreamFallbackError` / `APIConnectionError: An error occurred during streaming`, and the client sees a dropped stream. The server **self-recovers**: subsequent requests succeed, and non-streaming requests were unaffected, so just retry the turn. No cloud fallback is wired for this by design (a dead GPU lane must error, not silently bill a cloud lane).

**Draft + quantized KV crashes the verify path (diagnosed 2026-08-25 on the qwen3_5 MTP draft; the same applies to the Inkling DSpark draft, so its KV quantization is off by default):** with `--kv-bits` *and* an MTP draft model, the draft-verify branch of mlx-vlm's qwen3_5 attention crashed on **every cache-hit request** (turn 2+ of any conversation): any quantized cache (`BatchQuantizedKVCache`, regardless of 4/8 bits) returns keys as a tuple of `(packed, scales, biases)` arrays, and `prefix_len = keys.shape[-2]` raised `AttributeError` → 500 `APIConnectionError`. Deterministic repro: the same request twice → 200 then 500. **The shipped `local-orch` config is MTP draft + UNquantized KV capped at 64k** (16GB KV budget): stable (3/3 cache-hit requests 200) and ~53% faster decode (37.8 vs 24.8 tok/s). `local-sub` (no drafter, 4-bit KV) is unaffected.

**Compacting big sessions on `opencode-local` produces empty summaries (measured 2026-08-25):** a `/compact` sends the whole transcript (~43k-72k tokens) to the driving lane; on `local-orch` (Qwen 3.8 nvfp4) both observed compacts completed a full prefill and then generated **3 tokens** and stopped — an effectively empty summary. Compacting large sessions via `opencode-cloud` (or at least the first compact of a huge session) is the workaround.

**`local-sub` shares the Inkling server (v1.55.0).** `local-sub` no longer has its own model: it fronts the same Inkling-2-Mini `mlx_vlm.server` on :8092 as `local-orch`, so the draft-verify and KV notes above apply to both. The old `nemotron_h` batching patch is gone.

- **Flaky `task`-tool calls.** Nemotron frequently emits malformed task calls (hallucinated `task_id`, missing `description`) that opencode rejects *before the tool runs* — the model then silently retries the identical broken call (measured: 444 consecutive errors; also 22 identical 38-token retries). Fix shipped: `client-bootstrap.sh` installs a `/fan-out` command and a `spawning-subagents` skill into `~/.config/opencode/` (in the default scope; a `--profiles-only` / `--no-opencode` client opts in with `--with-guardrails`). The recipe must sit in the **user message** (`/fan-out` does this); placing it in system instructions made failures worse. With it: 3/3 valid parallel task calls, zero schema errors. This matters less now that Nemotron is the *subagent* lane rather than the driver — but it still applies to whatever small local model is driving.
- **Residual model limits.** Bare tool calls (read/write/bash) are reliable; single delegation works. Complex multi-brief orchestration exceeds the 30B model — it duplicates briefs or stops to ask clarifying questions instead of integrating. This is exactly why it sits on `local-sub` and `local-orch` (Qwen) drives.
- **Headless-run doom signature.** Watch the *server* log (opencode's `--format json` stream lags and misses in-flight loops): 3+ consecutive requests with identical generated-token counts and `finish_reason=tool_calls` = kill it.

## Ports

| Port | Purpose | Started by |
|---|---|---|
| **8090** | The endpoint — every lane, for every client | `ferry up` (cloud lanes; `--with-local` adds the GPU lanes) |
| **8091** | Live route-proxy dashboard (localhost only) | `ferry dash` |
| **8092** | `local-orch` / `local-sub` shared Inkling MLX backend (**internal**; clients use 8090) | `ferry up --with-local` |
| ~~8093~~ | Retired in v1.55.0: `local-sub` now shares the `local-orch` server on 8092 | (none) |
| **8094** | Dedicated `schematron` extraction door: ONLY that lane, served beside the main endpoint (the lane runs off-box, so no GPU) | `ferry up --schematron` |
| **8095** | LAN share server — client bootstrap, model/file ferry routes, client telemetry | `ferry share` |
| **8096** | HuggingFace pass-through proxy (experimental) | `ferry serve-hf` |
| **8097** | General HTTP(S) download forward proxy (`--bind ADDR` limits it to one address) | `ferry serve-proxy` |
| **8098** | Reverse-relay control port — a client dials this to register, then publishes one of its own local ports through the host | `ferry relay` |
| **8099** | Browser VNC viewer + WebSocket bridge onto ports published with `ferry expose-vnc` | `ferry serve-vnc` |
| ~~8100~~ | Retired in v1.55.0: the `local-schematron` MLX backend; `schematron` now runs off-box. Still reserved and freed by `ferry down` | (none) |
| **8101** | Default public port for a client's sshd published with `ferry expose-tmux` (a relay publish target, not a listener of its own) | `ferry expose-tmux` |
| **9099** | Default netcat port for direct `ferry send` / `ferry receive` | `ferry send` / `ferry receive` |
| **3001 / 8429 / 9428 / 9092** | Grafana / VictoriaMetrics / VictoriaLogs / metrics exporter (localhost only) | `ferry dash --grafana` |

## Test suite detail

Run every Python suite, the dashboard JavaScript checks, and the generated CLI guard from the repository root with one command. Python tests use `unittest`; a few import PyYAML, the one third-party module they need, which `requirements-test.txt` declares. The runner gives each suite that module through uv, so a fresh checkout needs only uv, zsh and Node.js; integration cases can also invoke command-line dependencies such as OpenSSL.

```bash
scripts/run-tests.zsh                            # build check, every Python suite, UI checks
scripts/run-tests.zsh lib/ferry-relay.test.py    # just the suites named
```

Suites run one at a time with no per-suite time cap: clientbootstrap and hostreset take ten minutes or more on a loaded machine, and a runner with a short cap reports that as a failure.

Each Python suite is also runnable on its own, with its deps: `uv run --no-project --with-requirements requirements-test.txt python lib/ferry-serve.test.py`. The ChatGPT compatibility and usage-hook suites exercise installed LiteLLM adapters when available; their installed-adapter cases skip when LiteLLM is absent. Optionally rerun both with the host's LiteLLM Python environment:

```bash
"$(uv tool dir)/litellm/bin/python" lib/ferry-chatgpt-compat.test.py
"$(uv tool dir)/litellm/bin/python" lib/ferry-usage-hook.test.py
```

`lib/ferry-install-size.test.py` keeps the install small: it runs both installers with a stand-in `uv`, and asks the real one which packages it would skip. After a litellm bump, run `ferry install` and then the suites that start the real front, to see that nothing new needs a skipped package.

The share and host-reset suites deliberately run the **real** embedded Python — extracted out of the built `ferry` and out of `host-reset.sh` — rather than a reimplementation, so an edit that breaks the shipped behaviour fails in the suite instead of on a laptop.

`python3 lib/ferry-front.test.py` now also covers the `CHATGPT_DEFAULT_INSTRUCTIONS` resolver — the env override, the `FERRY_CHATGPT_INSTRUCTIONS` path and `off` cases, the user config file, and the shipped fallback — alongside its existing `/v1/models` filtering suite.

The client-scope suite goes further: it runs `client-bootstrap.sh`, `client-reset.sh` and `client-cleanup.sh` end-to-end against a throwaway `$HOME` and a stub host that serves `/v1/models` and the repo's own `ferry`. The property it defends is an *absence* — that the narrow scopes never create `~/.config/opencode`, and that cleanup leaves everything that isn't ferry's standing — and an absence is only proved by looking. The client-bootstrap and host-reset suites cover the `using-the-goal-plugin` skill the same way they already cover the `spawning-subagents` guardrail.

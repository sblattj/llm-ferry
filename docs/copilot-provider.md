# GitHub Copilot as a ferry provider

If a machine already has a GitHub Copilot plan, ferry can serve lanes from it.
Claude Code, Codex, OpenCode or anything else pointed at ferry then runs on
Copilot's models (GPT, Claude, Gemini, whatever the plan offers), with ferry's
usual per-device keys, fleets and dashboards in front.

This is the opposite direction from `ferry copilot`, which points the Copilot
**CLI** at ferry. `ferry auth-copilot` points ferry at **Copilot**.

## Sign in once

```bash
ferry auth-copilot login     # prints a URL and a code; approve it in a browser signed in to GitHub
# or, if VS Code / JetBrains / another Copilot client is already signed in here:
ferry auth-copilot import
ferry auth-copilot status    # GitHub Copilot: signed in as <login>; Copilot token valid until ...
ferry auth-copilot models    # the lane model names this plan can use
```

`import` looks for a GitHub sign-in that another Copilot client already saved
on this machine: `~/.config/github-copilot/apps.json` or `hosts.json` (VS Code,
JetBrains, Vim/Neovim plugins), litellm's own token file, and copilot-api's.
It copies the token; it never changes those files.

Tokens are kept 0600 in `~/.config/ferry/copilot` (directory 0700). Move them
with `FERRY_COPILOT_DIR`. `ferry auth-copilot logout` deletes them.

## Add lanes

Lanes use litellm's `github_copilot/` provider. No `api_key`: ferry supplies it.

```yaml
model_list:
  - model_name: copilot-gpt
    litellm_params:
      model: github_copilot/gpt-4.1
      timeout: 600
    model_info:
      public: true
  - model_name: copilot-sonnet
    litellm_params:
      model: github_copilot/claude-sonnet-4.5
      timeout: 600
    model_info:
      public: true
```

`litellm-route-example.yaml` carries the same block commented out. Take the
model ids from `ferry auth-copilot models`; plans differ. Then `ferry reload`.

Both client dialects work:

- OpenAI chat (`/v1/chat/completions`), streaming or not.
- Anthropic Messages (`/v1/messages`) for Claude models, which litellm passes
  straight to Copilot's own Messages endpoint. This is the path Claude Code uses.

Embedding lanes (`github_copilot/text-embedding-3-small`, `mode: embedding`)
and `/v1/responses` go through the same sign-in handling.

## How it works

Copilot uses two tokens:

1. A long-lived **GitHub OAuth token** from the device-code sign-in (the same
   public client id the editor plugins use, scope `read:user`).
2. A short-lived **Copilot token** (about 25 minutes) that the GitHub token is
   exchanged for at `api.github.com/copilot_internal/v2/token`. The exchange
   also says which API host this account should call (individual, business and
   enterprise plans differ).

`front/ferry_copilot_auth.py` owns both. The front's hook
(`install_copilot_auth_hook` in `front/ferry_front.py`) plugs it into litellm's
`github_copilot` provider:

- Each request gets the cached Copilot token, exchanged again a minute before
  GitHub's suggested refresh time. Concurrent requests share one exchange (file lock).
- If GitHub is down or slow at refresh time (network error, 5xx, 429), the
  cached token keeps serving while it has at least 30 seconds left. After a
  failed exchange, the server waits 30 seconds before trying GitHub again, and
  requests that arrived during that exchange share its result, so an outage
  costs one slow request per 30 seconds per server process, not every request.
  The exchange times out after 10 seconds per network step; a DNS outage can
  take longer.
- Errors keep their meaning: signed out or the sign-in rejected is a 401, no
  Copilot seat on the account is a 403, GitHub failing is a 5xx (GitHub's own
  status, or 503 when it cannot be reached).
- A 401 from Copilot drops the cached token, so a following request exchanges
  again. litellm's router may cool a lane down for a few seconds after a 401
  (its `disable_cooldowns` setting turns that off), so the retry that recovers
  is the first one after the cooldown, not necessarily the very next one.
- The API host comes from the exchange, so business and enterprise accounts
  reach the right endpoint without configuration.
- A signed-out host answers Copilot lanes with a **401 that names the fix**
  (`ferry auth-copilot login`). Stock litellm would start a device-code sign-in
  inside the server and hold the request for minutes; ferry never does.
- Signing in takes effect on the next request; no reload needed. Signing out
  (`logout`) or signing in as someone else stops the old Copilot token at
  once: the cache is tied to the GitHub token it came from.

`ferry status` on the host shows one Copilot line when the host uses it (a
saved GitHub token exists, or the config has an uncommented `github_copilot/`
lane).

## Environment knobs

| Variable | Default | Use |
|---|---|---|
| `FERRY_COPILOT_DIR` | `~/.config/ferry/copilot` | where the tokens live |
| `FERRY_COPILOT_API_BASE` | from the token exchange | force a Copilot API host |
| `GITHUB_COPILOT_API_BASE` | (litellm's own) | used only while signed out; signed in, the exchange's host wins (use `FERRY_COPILOT_API_BASE` to override) |
| `FERRY_COPILOT_GITHUB_URL` / `FERRY_COPILOT_GITHUB_API` | `https://github.com` / `https://api.github.com` | GitHub hosts (tests point these at a stub) |

## Fine print

- Use it with your own Copilot plan. GitHub's terms for Copilot apply, and its
  rate limits and premium-request quotas apply to everything ferry sends.
- Copilot's API is the one the editor plugins use. It is not a public,
  versioned API, and GitHub can change it.
- Prior art: [copilot-api](https://github.com/ericc-ch/copilot-api) (MIT) exposes
  Copilot as an OpenAI/Anthropic endpoint on its own. Ferry builds on litellm's
  `github_copilot` provider and adds the sign-in handling above; no code was
  copied from copilot-api.

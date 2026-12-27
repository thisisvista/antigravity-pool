# antigravity-pool

A local multi-account gateway for Google Antigravity, in the spirit of
claude-pool: several Google accounts, automatic rotation when one runs out
of quota, and a localhost API shaped like OpenAI and Anthropic.

Requests run through the official `agy` CLI — one isolated HOME per account —
so traffic comes from Google's own client instead of a reimplemented
internal API. That is deliberate: accounts calling the Code Assist backend
from third-party clients have been flagged with `TOS_VIOLATION` and
suspended. Rotating accounts to stretch quota can still break Google's
terms; use accounts you own and accept that risk.

## Requirements

- Python 3.10+ (standard library only)
- Google Antigravity CLI (`agy`): `curl -fsSL https://antigravity.google/cli/install.sh | bash`

## Quick start

```bash
git clone https://github.com/thisisvista/antigravity-pool.git
cd antigravity-pool
curl -fsSL https://antigravity.google/cli/install.sh | bash   # installs agy

# Sign in each Google account once (interactive OAuth; over SSH it prints
# a URL and asks for the code back). The account is verified after login;
# accounts without Antigravity CLI access are rejected and removed.
./antigravity_pool.py add-account main
./antigravity_pool.py add-account second

./antigravity_pool.py accounts
./antigravity_pool.py ask "Reply with exactly: pool-ok"

# Local gateway (loopback only, refuses other hosts)
./antigravity_pool.py serve --port 8788
```

If `agy` is not on your PATH, point `AGY_BIN` at it:
`AGY_BIN=~/.local/bin/agy ./antigravity_pool.py ask "..."`.

Call the gateway like OpenAI:

```bash
KEY=$(cat ~/.antigravity-pool/api_key)
curl -s http://127.0.0.1:8788/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model":"antigravity-default",
       "messages":[{"role":"user","content":"Reply with exactly: pool-ok"}]}'
```

Note: an account that works in the Antigravity app or web can still be
rejected by the CLI (region or account-type eligibility). `add-account`
detects that and keeps the pool clean.

The gateway API key is generated at `~/.antigravity-pool/api_key` (0600).
Account state lives under `~/.antigravity-pool/accounts/<name>/`.

Endpoints:

- `POST /v1/chat/completions` — OpenAI shape, `stream: true` supported
- `POST /v1/messages` — Anthropic shape, `stream: true` supported
- `GET /v1/models` — real model list from `agy models` (cached 1h)
- `GET /v1/accounts`, `GET /v1/usage`, `GET /v1/limits` — per-account
  quota from `agy usage` (cached 5m)
- `GET /health`

Streaming is real: with `stream: true` (and no tools) text deltas are
forwarded from `agy` stream-json as they arrive.

Tool calling works on both POST endpoints: declare `tools` (and optionally
`tool_choice`) in the usual OpenAI or Anthropic shape and the gateway
returns `tool_calls` / `tool_use` blocks for your client to execute, then
accepts the tool results in the next request's history. Because `agy`
headless only takes a prompt and returns text, calls are emulated with a
strict JSON protocol in the prompt and validated against the declared
schemas (unknown tools, missing required arguments and wrong types are
rejected, with one repair retry). The gateway never executes tools itself.

When an account reports quota exhaustion it cools down for an hour and the
request retries on the next account.

## Tests

```bash
python3 tests/test_pool.py
```

## Limits

- One prompt per request; conversation history is flattened into the prompt.
- Tool calling is prompt-emulated, so a model can occasionally return
  malformed calls; validation plus one repair retry keeps that from
  reaching the client, at the cost of an extra request.
- Quota rotation still reacts to failures; `/v1/usage` reports the
  remaining quota but does not pre-emptively rotate.

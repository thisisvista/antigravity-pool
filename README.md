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

## Use

```bash
# Sign in each Google account once (interactive OAuth; over SSH it prints
# a URL and asks for the code back)
./antigravity_pool.py add-account main
./antigravity_pool.py add-account second

./antigravity_pool.py accounts
./antigravity_pool.py ask "Reply with exactly: pool-ok"

# Local gateway (loopback only, refuses other hosts)
./antigravity_pool.py serve --port 8788
```

The gateway API key is generated at `~/.antigravity-pool/api_key` (0600).
Account state lives under `~/.antigravity-pool/accounts/<name>/`.

Endpoints:

- `POST /v1/chat/completions` — OpenAI shape, `stream: true` supported
- `POST /v1/messages` — Anthropic shape
- `GET /v1/models`, `GET /v1/accounts`, `GET /health`

When an account reports quota exhaustion it cools down for an hour and the
request retries on the next account.

## Tests

```bash
python3 tests/test_pool.py
```

## Limits

- One prompt per request; conversation history is flattened into the prompt.
- Tool calling is not translated yet.
- Quota windows are inferred from failures, not read from Google's quota API.

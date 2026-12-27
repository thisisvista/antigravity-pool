#!/usr/bin/env python3
"""antigravity-pool: a local multi-account gateway for Google Antigravity.

Requests run through the official `agy` CLI, one isolated HOME per Google
account, so traffic comes from Google's own client. The gateway listens on
localhost only and speaks OpenAI- and Anthropic-shaped APIs, rotating to the
next account when one reports quota exhaustion.
"""
import argparse, json, os, pathlib, re, secrets, subprocess, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(os.environ.get("ANTIGRAVITY_POOL_HOME",
                                   pathlib.Path.home() / ".antigravity-pool"))
AGY = os.environ.get("AGY_BIN", "agy")
QUOTA_RE = re.compile(r"quota|rate.?limit|resource.?exhausted|\b429\b|too many requests",
                      re.IGNORECASE)
DEFAULT_MODEL = "antigravity-default"


def account_dirs():
    base = ROOT / "accounts"
    if not base.exists():
        return []
    return sorted(p for p in base.iterdir() if p.is_dir())


def state_path():
    return ROOT / "state.json"


def load_state():
    try:
        return json.loads(state_path().read_text())
    except Exception:
        return {"cooldowns": {}, "last_used": None}


def save_state(state):
    ROOT.mkdir(parents=True, exist_ok=True)
    state_path().write_text(json.dumps(state, indent=1))
    os.chmod(state_path(), 0o600)


def api_key():
    path = ROOT / "api_key"
    if path.exists():
        return path.read_text().strip()
    ROOT.mkdir(parents=True, exist_ok=True)
    key = "agp-" + secrets.token_hex(24)
    path.write_text(key)
    os.chmod(path, 0o600)
    return key


def account_env(home: pathlib.Path):
    # Hide the desktop keyring (D-Bus Secret Service): agy then stores its
    # token in a file under the account HOME, which keeps accounts isolated
    # and works from systemd where no session bus exists.
    env = dict(os.environ, HOME=str(home))
    env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    env.pop("XDG_RUNTIME_DIR", None)
    return env


def run_agy(account: pathlib.Path, prompt: str, model: str | None, timeout=600):
    """Run one headless agy prompt under the account's isolated HOME."""
    home = account / "home"
    home.mkdir(parents=True, exist_ok=True)
    work = account / "work"
    work.mkdir(parents=True, exist_ok=True)
    env = account_env(home)
    cmd = [AGY, "-p", prompt, "--output-format", "json"]
    if model and model != DEFAULT_MODEL:
        cmd += ["--model", model]
    proc = subprocess.run(cmd, cwd=work, env=env, capture_output=True,
                          text=True, timeout=timeout)
    out = (proc.stdout or "").strip()
    text, usage = out, {}
    try:
        data = json.loads(out)
        text = data.get("response") or data.get("text") or out
        usage = data.get("usage") or {}
        status = str(data.get("status", "")).lower()
        if status and status not in ("ok", "success", "completed"):
            raise RuntimeError(f"agy status={status}: {text[:300]}")
    except json.JSONDecodeError:
        pass
    blob = f"{text}\n{proc.stderr or ''}"
    if proc.returncode != 0 or QUOTA_RE.search(blob):
        raise RuntimeError(blob.strip()[:500] or f"agy exited {proc.returncode}")
    if not text:
        raise RuntimeError("agy returned an empty response")
    return text, usage


def ask(prompt: str, model: str | None = None):
    accounts = account_dirs()
    if not accounts:
        raise RuntimeError("no accounts; run: antigravity-pool add-account <name>")
    state = load_state()
    now = time.time()
    ordered = sorted(accounts,
                     key=lambda a: state["cooldowns"].get(a.name, 0) > now)
    errors = []
    for account in ordered:
        if state["cooldowns"].get(account.name, 0) > now:
            continue
        try:
            text, usage = run_agy(account, prompt, model)
            state["last_used"] = account.name
            state["cooldowns"].pop(account.name, None)
            save_state(state)
            return text, usage, account.name
        except Exception as exc:
            errors.append(f"{account.name}: {exc}")
            if QUOTA_RE.search(str(exc)):
                state["cooldowns"][account.name] = now + 3600
                save_state(state)
    raise RuntimeError("all accounts failed: " + " | ".join(errors))


def flatten_messages(messages):
    parts = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if isinstance(content, list):
            content = "\n".join(c.get("text", "") for c in content
                                 if isinstance(c, dict))
        if content:
            parts.append(f"[{role}]\n{content}")
    return "\n\n".join(parts)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        auth = self.headers.get("Authorization", "")
        return auth == f"Bearer {api_key()}" or \
            self.headers.get("x-api-key") == api_key()

    def do_GET(self):
        if self.path == "/v1/models":
            return self._send(200, {"data": [{
                "id": DEFAULT_MODEL, "object": "model",
                "owned_by": "antigravity-pool"}]})
        if self.path == "/v1/accounts":
            state = load_state()
            now = time.time()
            return self._send(200, {"accounts": [{
                "name": a.name,
                "cooling_down": state["cooldowns"].get(a.name, 0) > now,
                "last_used": state.get("last_used") == a.name,
            } for a in account_dirs()]})
        if self.path in ("/", "/health"):
            return self._send(200, {"ok": True, "accounts": len(account_dirs())})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        try:
            payload = json.loads(self.rfile.read(
                int(self.headers.get("Content-Length", 0))) or b"{}")
        except Exception:
            return self._send(400, {"error": "invalid json"})
        prompt = flatten_messages(payload.get("messages", []))
        if payload.get("system"):
            system = payload["system"]
            if isinstance(system, list):
                system = "\n".join(s.get("text", "") for s in system
                                    if isinstance(s, dict))
            prompt = f"[system]\n{system}\n\n{prompt}"
        if not prompt.strip():
            return self._send(400, {"error": "no messages"})
        model = payload.get("model") or DEFAULT_MODEL
        try:
            text, usage, account = ask(prompt, model)
        except Exception as exc:
            return self._send(502, {"error": str(exc)})
        if self.path == "/v1/messages":
            return self._send(200, {
                "id": "msg_" + secrets.token_hex(8), "type": "message",
                "role": "assistant", "model": model,
                "content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": usage.get("input_tokens", 0),
                          "output_tokens": usage.get("output_tokens", 0)}})
        if self.path == "/v1/chat/completions":
            if payload.get("stream"):
                chunk = {"id": "chatcmpl-" + secrets.token_hex(8),
                         "object": "chat.completion.chunk", "model": model,
                         "choices": [{"index": 0,
                                      "delta": {"content": text},
                                      "finish_reason": "stop"}]}
                body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            return self._send(200, {
                "id": "chatcmpl-" + secrets.token_hex(8),
                "object": "chat.completion", "model": model,
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant",
                                         "content": text}}],
                "usage": usage, "account": account})
        return self._send(404, {"error": "not found"})


def cmd_add_account(name):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        sys.exit("account name: letters, digits, - and _ only")
    account = ROOT / "accounts" / name
    home = account / "home"
    home.mkdir(parents=True, exist_ok=True)
    (account / "work").mkdir(parents=True, exist_ok=True)
    print(f"Signing in account '{name}'. Follow the Google sign-in flow; "
          "over SSH, open the printed URL and paste the code back.")
    subprocess.run([AGY, "login"], cwd=account / "work",
                   env=account_env(home))
    # agy login exits 0 even when Google rejects the account, so verify
    # with a quota read; an unverified account would poison the pool.
    check = subprocess.run([AGY, "usage"], cwd=account / "work",
                           env=account_env(home), capture_output=True,
                           text=True, timeout=120)
    if check.returncode != 0 or not check.stdout.strip():
        import shutil
        shutil.rmtree(account, ignore_errors=True)
        sys.exit(f"account '{name}' did not verify (no Antigravity CLI "
                 "access?) and was removed from the pool")
    print(f"Account '{name}' verified: {check.stdout.strip().splitlines()[0]}")
    print("Now verify with: antigravity-pool ask 'Reply with exactly: pool-ok'")


def main():
    parser = argparse.ArgumentParser(prog="antigravity-pool")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("accounts")
    p = sub.add_parser("add-account"); p.add_argument("name")
    p = sub.add_parser("ask"); p.add_argument("prompt")
    p.add_argument("--model")
    p = sub.add_parser("serve")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8788)
    args = parser.parse_args()

    if args.cmd == "accounts":
        state = load_state()
        for a in account_dirs():
            cooling = state["cooldowns"].get(a.name, 0) > time.time()
            print(a.name, "cooling-down" if cooling else "ready")
    elif args.cmd == "add-account":
        cmd_add_account(args.name)
    elif args.cmd == "ask":
        text, _, account = ask(args.prompt, args.model)
        print(text)
        print(f"[account: {account}]", file=sys.stderr)
    elif args.cmd == "serve":
        if args.host not in ("127.0.0.1", "localhost", "::1"):
            sys.exit("refusing non-loopback host; keep the gateway local")
        api_key()
        server = ThreadingHTTPServer((args.host, args.port), Handler)
        print(f"antigravity-pool on http://{args.host}:{args.port} "
              f"({len(account_dirs())} accounts)")
        server.serve_forever()


if __name__ == "__main__":
    main()

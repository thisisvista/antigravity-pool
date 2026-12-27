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
    # systemd services start with a bare environment; agy silent auth
    # needs these present to find its stored token.
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("USER", "ubuntu")
    env.setdefault("LOGNAME", env["USER"])
    env.setdefault("LANG", "C.UTF-8")
    # agy only reads its file token in remote/SSH sessions; without this
    # marker silent auth fails under systemd even with a valid token.
    env.setdefault("SSH_CONNECTION", "127.0.0.1 22 127.0.0.1 22")
    return env


def run_agy(account: pathlib.Path, prompt: str, model: str | None, timeout=600):
    """Run one headless agy prompt under the account's isolated HOME."""
    home = account / "home"
    home.mkdir(parents=True, exist_ok=True)
    work = account / "work"
    work.mkdir(parents=True, exist_ok=True)
    env = account_env(home)
    # plan mode: answer only, no file edits or shell commands from prompts
    cmd = [AGY, "-p", prompt, "--output-format", "json", "--mode", "plan"]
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


_cache = {}


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    value = fn()
    _cache[key] = (time.time() + ttl, value)
    return value


def parse_usage(text):
    """Parse `agy usage` TSV: family, window, percent remaining, reset."""
    rows = []
    for line in text.strip().splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        pct = re.search(r"(\d+(?:\.\d+)?)%", parts[2])
        rows.append({
            "family": parts[0], "window": parts[1],
            "remaining_percent": float(pct.group(1)) if pct else None,
            "resets_at": parts[3] if len(parts) > 3 else None})
    return rows


def parse_models(text):
    models = []
    for line in text.strip().splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and " " not in parts[0]:
            models.append({"id": parts[0], "name": parts[1]})
    return models


def _agy_read(account, args):
    home = account / "home"
    proc = subprocess.run([AGY] + args, cwd=account / "work",
                          env=account_env(home), capture_output=True,
                          text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[:300])
    return proc.stdout


def account_usage(account):
    return _cached(f"usage:{account.name}", 300,
                   lambda: parse_usage(_agy_read(account, ["usage"])))


def account_models(account):
    return _cached(f"models:{account.name}", 3600,
                   lambda: parse_models(_agy_read(account, ["models"])))


def run_agy_stream(account, prompt, model):
    """Yield text deltas from agy stream-json as they arrive."""
    home = account / "home"
    home.mkdir(parents=True, exist_ok=True)
    work = account / "work"
    work.mkdir(parents=True, exist_ok=True)
    cmd = [AGY, "-p", prompt, "--output-format", "stream-json",
           "--mode", "plan"]
    if model and model != DEFAULT_MODEL:
        cmd += ["--model", model]
    proc = subprocess.Popen(cmd, cwd=work, env=account_env(home),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)
    saw_text = False
    try:
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("event") == "step_update":
                delta = (event.get("step_update") or {}).get("text_delta")
                if delta:
                    saw_text = True
                    yield delta
            elif event.get("event") == "result":
                result = event.get("result") or {}
                if str(result.get("status", "")).lower() not in (
                        "ok", "success", "completed", ""):
                    raise RuntimeError(
                        f"agy status={result.get('status')}: "
                        f"{result.get('error') or result.get('response', '')[:300]}")
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    if not saw_text:
        err = (proc.stderr.read() if proc.stderr else "") or ""
        raise RuntimeError(err.strip()[:500] or "agy stream returned no text")


def ask_stream(prompt, model=None):
    """Yield (delta, account_name); rotate only before the first delta."""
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
        started = False
        try:
            for delta in run_agy_stream(account, prompt, model):
                started = True
                yield delta, account.name
            state["last_used"] = account.name
            state["cooldowns"].pop(account.name, None)
            save_state(state)
            return
        except Exception as exc:
            if started:
                raise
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
            blocks = []
            for c in content:
                if not isinstance(c, dict):
                    continue
                kind = c.get("type")
                if kind == "text":
                    blocks.append(c.get("text", ""))
                elif kind == "tool_use":
                    blocks.append("[tool_use %s %s] %s" % (
                        c.get("id", ""), c.get("name", ""),
                        json.dumps(c.get("input", {}), ensure_ascii=False)))
                elif kind == "tool_result":
                    inner = c.get("content", "")
                    if isinstance(inner, list):
                        inner = "\n".join(b.get("text", "") for b in inner
                                           if isinstance(b, dict))
                    blocks.append("[tool_result %s] %s" % (
                        c.get("tool_use_id", ""), inner))
                elif c.get("text"):
                    blocks.append(c["text"])
            content = "\n".join(b for b in blocks if b)
        if m.get("tool_calls"):
            calls = []
            for call in m["tool_calls"]:
                fn = call.get("function", {})
                calls.append("[tool_call %s %s] %s" % (
                    call.get("id", ""), fn.get("name", ""),
                    fn.get("arguments", "{}")))
            content = "\n".join(x for x in [content] + calls if x)
        if role == "tool":
            content = "[tool_result %s] %s" % (
                m.get("tool_call_id", ""), content)
            role = "user"
        if content:
            parts.append(f"[{role}]\n{content}")
    return "\n\n".join(parts)


# --- Tool calling -----------------------------------------------------------
# agy headless takes a prompt and returns text, so external tools are
# emulated with a strict JSON protocol in the prompt: the model either
# answers with text or proposes tool calls, which the *client* executes.
# Calls are validated against the declared tools before they are returned.

def normalize_tools(payload):
    """Return [{name, description, parameters}] from either API shape."""
    tools = []
    for tool in payload.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) \
            else tool
        name = fn.get("name")
        if not name:
            continue
        tools.append({
            "name": name,
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters") or fn.get("input_schema")
            or {"type": "object", "properties": {}},
        })
    return tools


def tool_choice(payload):
    """Return (mode, name): mode is auto, none, required, or specific."""
    choice = payload.get("tool_choice")
    if choice is None:
        return "auto", None
    if isinstance(choice, str):
        return ("required" if choice == "required" else choice), None
    if isinstance(choice, dict):
        kind = choice.get("type")
        if kind in ("function", "tool"):
            fn = choice.get("function") or choice
            return "specific", fn.get("name")
        if kind == "any":
            return "required", None
        if kind in ("auto", "none"):
            return kind, None
    return "auto", None


def tool_prompt(prompt, tools, mode, specific):
    instruction = [
        "[tool protocol]",
        "You may call the tools below. The client executes them; you only",
        "propose calls. Reply with ONLY one JSON object, no markdown fences:",
        '  {"type": "text", "text": "<your answer>"}',
        '  {"type": "tool_calls", "text": "<optional short note>",',
        '   "calls": [{"name": "<tool name>", "arguments": {<args>}}]}',
        "Use tool_calls when a tool is needed to answer; otherwise text.",
        "Arguments must match the tool schema exactly.",
    ]
    if mode == "required":
        instruction.append("You MUST call at least one tool in this reply.")
    if mode == "specific" and specific:
        instruction.append(f"You MUST call the tool named {specific}.")
    instruction.append("Tools:")
    instruction.append(json.dumps(tools, ensure_ascii=False))
    return "\n".join(instruction) + "\n\n" + prompt


def _type_ok(value, kind):
    return {
        "string": isinstance(value, str),
        "number": isinstance(value, (int, float))
        and not isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
        "null": value is None,
    }.get(kind, True)


def validate_calls(calls, tools, mode, specific):
    """Return an error string, or None when the calls are acceptable."""
    if not isinstance(calls, list) or not calls:
        return "calls must be a non-empty list"
    by_name = {t["name"]: t for t in tools}
    for call in calls:
        if not isinstance(call, dict):
            return "each call must be an object"
        name = call.get("name")
        if name not in by_name:
            return f"unknown tool: {name}"
        if mode == "specific" and name != specific:
            return f"must call {specific}, not {name}"
        args = call.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
                call["arguments"] = args
            except Exception:
                return f"arguments for {name} are not valid JSON"
        if not isinstance(args, dict):
            return f"arguments for {name} must be an object"
        schema = by_name[name]["parameters"] or {}
        props = schema.get("properties") or {}
        for required in schema.get("required") or []:
            if required not in args:
                return f"{name} is missing required argument: {required}"
        if schema.get("additionalProperties") is False:
            extra = set(args) - set(props)
            if extra:
                return f"{name} got unknown arguments: {sorted(extra)}"
        for key, value in args.items():
            spec = props.get(key) or {}
            kind = spec.get("type")
            if kind and not _type_ok(value, kind):
                return f"{name}.{key} must be {kind}"
            if "enum" in spec and value not in spec["enum"]:
                return f"{name}.{key} must be one of {spec['enum']}"
    return None


def parse_tool_reply(text, tools, mode, specific):
    """Parse the model's JSON reply.

    Returns (answer_text, calls) where calls is None for a text answer.
    Raises ValueError with a repair-friendly message on bad output.
    """
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("reply was not a JSON object")
    try:
        data = json.loads(cleaned[start:end + 1])
    except Exception:
        raise ValueError("reply JSON did not parse")
    if not isinstance(data, dict):
        raise ValueError("reply must be a JSON object")
    kind = data.get("type")
    if kind == "text":
        if mode in ("required", "specific"):
            raise ValueError("a tool call was required but text was returned")
        return str(data.get("text", "")), None
    if kind == "tool_calls":
        calls = data.get("calls")
        error = validate_calls(calls, tools, mode, specific)
        if error:
            raise ValueError(error)
        return str(data.get("text", "") or ""), calls
    raise ValueError('type must be "text" or "tool_calls"')


def ask_with_tools(prompt, model, tools, mode, specific):
    """Ask the pool, translating tool calls; one repair retry on bad JSON."""
    full = tool_prompt(prompt, tools, mode, specific)
    text, usage, account = ask(full, model)
    try:
        answer, calls = parse_tool_reply(text, tools, mode, specific)
        return answer, calls, usage, account
    except ValueError as exc:
        repair = (
            full + "\n\n[repair]\nYour previous reply was invalid: "
            f"{exc}\nPrevious reply:\n{text[:2000]}\n"
            "Reply again with ONLY the JSON object described above.")
        text, usage, account = ask(repair, model)
        answer, calls = parse_tool_reply(text, tools, mode, specific)
        return answer, calls, usage, account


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

    def _send_sse(self, events):
        body = "".join(
            f"event: {name}\ndata: {json.dumps(data)}\n\n"
            for name, data in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        auth = self.headers.get("Authorization", "")
        return auth == f"Bearer {api_key()}" or \
            self.headers.get("x-api-key") == api_key()

    def do_GET(self):
        if self.path == "/v1/models":
            data = [{"id": DEFAULT_MODEL, "object": "model",
                     "owned_by": "antigravity-pool"}]
            seen = {DEFAULT_MODEL}
            for account in account_dirs():
                try:
                    for m in account_models(account):
                        if m["id"] not in seen:
                            seen.add(m["id"])
                            data.append({"id": m["id"], "object": "model",
                                         "owned_by": "antigravity",
                                         "name": m["name"]})
                except Exception:
                    continue
            return self._send(200, {"data": data})
        if self.path in ("/v1/accounts", "/v1/usage", "/v1/limits"):
            state = load_state()
            now = time.time()
            accounts = []
            for a in account_dirs():
                entry = {
                    "name": a.name,
                    "cooling_down": state["cooldowns"].get(a.name, 0) > now,
                    "last_used": state.get("last_used") == a.name}
                try:
                    entry["usage"] = account_usage(a)
                except Exception as exc:
                    entry["usage_error"] = str(exc)
                accounts.append(entry)
            return self._send(200, {"accounts": accounts})
        if self.path in ("/", "/health"):
            return self._send(200, {"ok": True, "accounts": len(account_dirs())})
        return self._send(404, {"error": "not found"})

    def _stream_reply(self, prompt, model):
        anthropic = self.path == "/v1/messages"
        msg_id = ("msg_" if anthropic else "chatcmpl-") + secrets.token_hex(8)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def emit(name, data):
            if anthropic:
                chunk = f"event: {name}\ndata: {json.dumps(data)}\n\n"
            else:
                chunk = f"data: {json.dumps(data)}\n\n"
            self.wfile.write(chunk.encode())
            self.wfile.flush()

        try:
            if anthropic:
                emit("message_start", {"type": "message_start", "message": {
                    "id": msg_id, "type": "message", "role": "assistant",
                    "model": model, "content": [], "stop_reason": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0}}})
                emit("content_block_start", {
                    "type": "content_block_start", "index": 0,
                    "content_block": {"type": "text", "text": ""}})
            for delta, _account in ask_stream(prompt, model):
                if anthropic:
                    emit("content_block_delta", {
                        "type": "content_block_delta", "index": 0,
                        "delta": {"type": "text_delta", "text": delta}})
                else:
                    emit(None, {"id": msg_id,
                                "object": "chat.completion.chunk",
                                "model": model, "choices": [{
                                    "index": 0,
                                    "delta": {"content": delta},
                                    "finish_reason": None}]})
            if anthropic:
                emit("content_block_stop",
                     {"type": "content_block_stop", "index": 0})
                emit("message_delta", {"type": "message_delta",
                                       "delta": {"stop_reason": "end_turn"},
                                       "usage": {"output_tokens": 0}})
                emit("message_stop", {"type": "message_stop"})
            else:
                emit(None, {"id": msg_id, "object": "chat.completion.chunk",
                            "model": model, "choices": [{
                                "index": 0, "delta": {},
                                "finish_reason": "stop"}]})
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
        except Exception as exc:
            try:
                if anthropic:
                    emit("error", {"type": "error",
                                   "error": {"message": str(exc)}})
                else:
                    emit(None, {"error": {"message": str(exc)}})
            except Exception:
                pass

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
        tools = normalize_tools(payload)
        mode, specific = tool_choice(payload)
        if mode == "specific" and specific not in {t["name"] for t in tools}:
            return self._send(400, {"error": f"unknown tool: {specific}"})
        calls = None
        if payload.get("stream") and not (tools and mode != "none") and \
                self.path in ("/v1/chat/completions", "/v1/messages"):
            return self._stream_reply(prompt, model)
        try:
            if tools and mode != "none":
                text, calls, usage, account = ask_with_tools(
                    prompt, model, tools, mode, specific)
            else:
                text, usage, account = ask(prompt, model)
        except Exception as exc:
            return self._send(502, {"error": str(exc)})
        if self.path == "/v1/messages":
            content = []
            if text:
                content.append({"type": "text", "text": text})
            for call in calls or []:
                content.append({
                    "type": "tool_use", "id": "toolu_" + secrets.token_hex(8),
                    "name": call["name"], "input": call["arguments"]})
            if not content:
                content.append({"type": "text", "text": ""})
            stop = "tool_use" if calls else "end_turn"
            usage_out = {"input_tokens": usage.get("input_tokens", 0),
                         "output_tokens": usage.get("output_tokens", 0)}
            msg_id = "msg_" + secrets.token_hex(8)
            if payload.get("stream"):
                events = [("message_start", {
                    "type": "message_start", "message": {
                        "id": msg_id, "type": "message", "role": "assistant",
                        "model": model, "content": [], "stop_reason": None,
                        "usage": usage_out}})]
                for i, block in enumerate(content):
                    if block["type"] == "text":
                        events.append(("content_block_start", {
                            "type": "content_block_start", "index": i,
                            "content_block": {"type": "text", "text": ""}}))
                        events.append(("content_block_delta", {
                            "type": "content_block_delta", "index": i,
                            "delta": {"type": "text_delta",
                                      "text": block["text"]}}))
                    else:
                        events.append(("content_block_start", {
                            "type": "content_block_start", "index": i,
                            "content_block": {
                                "type": "tool_use", "id": block["id"],
                                "name": block["name"], "input": {}}}))
                        events.append(("content_block_delta", {
                            "type": "content_block_delta", "index": i,
                            "delta": {"type": "input_json_delta",
                                      "partial_json": json.dumps(
                                          block["input"])}}))
                    events.append(("content_block_stop", {
                        "type": "content_block_stop", "index": i}))
                events.append(("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop},
                    "usage": usage_out}))
                events.append(("message_stop", {"type": "message_stop"}))
                return self._send_sse(events)
            return self._send(200, {
                "id": msg_id, "type": "message",
                "role": "assistant", "model": model,
                "content": content, "stop_reason": stop,
                "usage": usage_out})
        if self.path == "/v1/chat/completions":
            tool_calls = [{
                "id": "call_" + secrets.token_hex(8), "type": "function",
                "function": {"name": call["name"],
                             "arguments": json.dumps(call["arguments"])}}
                for call in calls or []]
            finish = "tool_calls" if tool_calls else "stop"
            if payload.get("stream"):
                delta = {"role": "assistant", "content": text or None}
                if tool_calls:
                    delta["tool_calls"] = [
                        dict(tc, index=i)
                        for i, tc in enumerate(tool_calls)]
                chunk = {"id": "chatcmpl-" + secrets.token_hex(8),
                         "object": "chat.completion.chunk", "model": model,
                         "choices": [{"index": 0, "delta": delta,
                                      "finish_reason": finish}]}
                body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            message = {"role": "assistant", "content": text or None}
            if tool_calls:
                message["tool_calls"] = tool_calls
            return self._send(200, {
                "id": "chatcmpl-" + secrets.token_hex(8),
                "object": "chat.completion", "model": model,
                "choices": [{"index": 0, "finish_reason": finish,
                             "message": message}],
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

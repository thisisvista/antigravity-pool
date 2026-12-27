import json, os, pathlib, stat, sys, tempfile, threading, urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
tmp = tempfile.mkdtemp()
os.environ["ANTIGRAVITY_POOL_HOME"] = tmp

# Fake agy: first account (home path contains 'first') is quota-exhausted.
fake = pathlib.Path(tmp) / "agy"
fake.write_text("""#!/usr/bin/env python3
import json, os, sys
prompt = sys.argv[2] if len(sys.argv) > 2 else ""
if sys.argv[1:2] == ["usage"]:
    print("Gemini Models\\tWeekly Limit Remaining\\t88%\\t2026-12-29T13:47:05Z")
elif sys.argv[1:2] == ["models"]:
    print("Fetching available models...", file=sys.stderr)
    print("gemini-test-high\\tGemini Test (High)")
elif "stream-json" in sys.argv:
    for delta in ("pool", "-ok"):
        print(json.dumps({"event": "step_update", "step_update": {
            "step_type": "agent_response", "text_delta": delta}}), flush=True)
    print(json.dumps({"event": "result", "result": {
        "status": "SUCCESS", "response": "pool-ok"}}))
elif "first" in os.environ["HOME"]:
    print(json.dumps({"status": "error", "response": "quota exhausted 429"}))
elif "[repair]" in prompt:
    reply = {"type": "tool_calls", "calls": [
        {"name": "get_weather", "arguments": {"city": "Tehran"}}]}
    print(json.dumps({"status": "ok", "response": json.dumps(reply)}))
elif "badtool" in prompt:
    reply = {"type": "tool_calls", "calls": [
        {"name": "nope", "arguments": {}}]}
    print(json.dumps({"status": "ok", "response": json.dumps(reply)}))
elif "[tool protocol]" in prompt and "weather" in prompt.lower():
    reply = {"type": "tool_calls", "calls": [
        {"name": "get_weather", "arguments": {"city": "Tehran"}}]}
    print(json.dumps({"status": "ok", "response": json.dumps(reply),
                      "usage": {"input_tokens": 3, "output_tokens": 2}}))
elif "[tool protocol]" in prompt:
    reply = {"type": "text", "text": "pool-ok"}
    print(json.dumps({"status": "ok", "response": json.dumps(reply)}))
else:
    print(json.dumps({"status": "ok", "response": "pool-ok",
                      "usage": {"input_tokens": 3, "output_tokens": 2}}))
""")
fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
os.environ["AGY_BIN"] = str(fake)

import antigravity_pool as pool

for name in ("first", "second"):
    (pathlib.Path(tmp) / "accounts" / name / "home").mkdir(parents=True)

text, usage, account = pool.ask("hello")
assert text == "pool-ok" and account == "second", (text, account)
state = pool.load_state()
assert state["cooldowns"]["first"] > 0, state
assert pool.flatten_messages(
    [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
) == "[user]\nhi"

server = pool.ThreadingHTTPServer(("127.0.0.1", 0), pool.Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
port = server.server_address[1]
req = urllib.request.Request(
    f"http://127.0.0.1:{port}/v1/chat/completions",
    data=json.dumps({"model": "antigravity-default",
                     "messages": [{"role": "user", "content": "hi"}]}).encode(),
    headers={"Authorization": f"Bearer {pool.api_key()}",
             "Content-Type": "application/json"})
with urllib.request.urlopen(req) as resp:
    body = json.load(resp)
assert body["choices"][0]["message"]["content"] == "pool-ok", body

# Tool history survives flattening in both shapes.
flat = pool.flatten_messages([
    {"role": "assistant", "content": None, "tool_calls": [{
        "id": "call_1", "type": "function",
        "function": {"name": "get_weather",
                     "arguments": '{"city": "Tehran"}'}}]},
    {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1",
         "content": "sunny"}]},
])
assert "[tool_call call_1 get_weather]" in flat, flat
assert flat.count("[tool_result") == 2, flat


def post(path, payload):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {pool.api_key()}",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as resp:
        return json.load(resp)


weather = {"type": "function", "function": {
    "name": "get_weather", "description": "Current weather",
    "parameters": {"type": "object",
                   "properties": {"city": {"type": "string"}},
                   "required": ["city"],
                   "additionalProperties": False}}}
body = post("/v1/chat/completions", {
    "model": "antigravity-default", "tools": [weather],
    "messages": [{"role": "user",
                  "content": "What is the weather in Tehran?"}]})
choice = body["choices"][0]
assert choice["finish_reason"] == "tool_calls", body
call = choice["message"]["tool_calls"][0]
assert call["function"]["name"] == "get_weather", body
assert json.loads(call["function"]["arguments"]) == {"city": "Tehran"}, body

# Invalid tool name triggers the repair retry and still succeeds.
body = post("/v1/chat/completions", {
    "model": "antigravity-default", "tools": [weather],
    "tool_choice": "required",
    "messages": [{"role": "user", "content": "badtool weather please"}]})
call = body["choices"][0]["message"]["tool_calls"][0]
assert call["function"]["name"] == "get_weather", body

# Anthropic shape.
body = post("/v1/messages", {
    "model": "antigravity-default",
    "tools": [{"name": "get_weather", "description": "Current weather",
               "input_schema": weather["function"]["parameters"]}],
    "messages": [{"role": "user",
                  "content": "What is the weather in Tehran?"}]})
assert body["stop_reason"] == "tool_use", body
block = body["content"][0]
assert block["type"] == "tool_use" and block["name"] == "get_weather", body
assert block["input"] == {"city": "Tehran"}, body

# Usage, models, and real streaming.
usage = pool.parse_usage(
    "Gemini Models\tWeekly Limit Remaining\t88%\t2026-12-29T13:47:05Z")
assert usage[0]["remaining_percent"] == 88.0, usage
assert pool.parse_models("gemini-test-high\tGemini Test (High)")[0]["id"] \
    == "gemini-test-high"
with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models") as resp:
    ids = [m["id"] for m in json.load(resp)["data"]]
assert "gemini-test-high" in ids, ids
with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/usage") as resp:
    accounts = json.load(resp)["accounts"]
assert accounts and accounts[0]["usage"][0]["remaining_percent"] == 88.0, accounts

req = urllib.request.Request(
    f"http://127.0.0.1:{port}/v1/chat/completions",
    data=json.dumps({"model": "antigravity-default", "stream": True,
                     "messages": [{"role": "user", "content": "hi"}]}).encode(),
    headers={"Authorization": f"Bearer {pool.api_key()}",
             "Content-Type": "application/json"})
with urllib.request.urlopen(req) as resp:
    streamed = resp.read().decode()
assert '"content": "pool"' in streamed and "[DONE]" in streamed, streamed

server.shutdown()
print("all tests passed")

import json, os, pathlib, stat, sys, tempfile, threading, urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
tmp = tempfile.mkdtemp()
os.environ["ANTIGRAVITY_POOL_HOME"] = tmp

# Fake agy: first account (home path contains 'first') is quota-exhausted.
fake = pathlib.Path(tmp) / "agy"
fake.write_text("""#!/usr/bin/env python3
import json, os, sys
if "first" in os.environ["HOME"]:
    print(json.dumps({"status": "error", "response": "quota exhausted 429"}))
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
server.shutdown()
print("all tests passed")

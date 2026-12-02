#!/usr/bin/env python3
# Selftest for the lamplighter Hermes memory provider. A stub HTTP server and a stand-in MemoryProvider ABC: no Hermes install, no real server.

import http.server
import importlib.util
import json
import os
import sys
import threading
import time
import types
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
failures = []


def check(name, cond, detail=""):
    if cond:
        print("ok  ", name)
    else:
        failures.append(name)
        print("FAIL", name, detail)


abc_mod = types.ModuleType("agent.memory_provider")


class MemoryProvider:
    pass


abc_mod.MemoryProvider = MemoryProvider
sys.modules["agent"] = types.ModuleType("agent")
sys.modules["agent.memory_provider"] = abc_mod

spec = importlib.util.spec_from_file_location("lamplighter_plugin", os.path.join(HERE, "__init__.py"))
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

COSINES = (0.9, 0.85, 0.8, 0.75, 0.72)
HITS = {"mode": "hybrid", "hits": [{"score": 1.0, "cosine": c, "coverage": 1.0,
                                    "memory": {"id": "m%d" % i, "title": "Title %d" % i, "body": "Body %d" % i}}
                                   for i, c in enumerate(COSINES, 1)]}


class Stub(http.server.BaseHTTPRequestHandler):
    mode = "ok"
    requests = []

    def log_message(self, *a):
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"null")
        Stub.requests.append((self.command, self.path, body, self.headers.get("Authorization")))
        if Stub.mode == "slow":
            time.sleep(2)
        status, out = 200, {}
        if Stub.mode == "500":
            status, out = 500, {"error": "boom"}
        elif self.path == "/v1/recall":
            out = HITS
        elif self.path == "/v1/memories":
            status, out = 201, {"id": "new1", "title": body.get("title")}
        elif self.path == "/v1/links":
            status, out = 201, {"from_id": body["from_id"], "to_id": body["to_id"]}
        elif self.path.endswith("/related"):
            out = []
        else:
            out = {"id": self.path.rsplit("/", 1)[-1], "title": "T", "body": "B"}
        data = json.dumps(out).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass

    do_GET = do_POST = do_DELETE = _handle


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


server = Server(("127.0.0.1", 0), Stub)
threading.Thread(target=server.serve_forever, daemon=True).start()
URL = "http://127.0.0.1:%d" % server.server_address[1]
QUERY = "how does the lamplighter embedder fall back to full text search"

for var in ("LAMPL_SERVER", "LAMPL_API_KEY", "LAMPL_PROJECT", "HERMES_HOME"):
    os.environ.pop(var, None)
os.environ["LAMPL_PUSH_BREAKER"] = "300"


def fresh(mode="ok"):
    Stub.mode, Stub.requests = mode, []
    os.environ["LAMPL_SERVER"], os.environ["LAMPL_API_KEY"] = URL, "lampl_test"
    p = plugin.LamplighterProvider()
    p.initialize("s1")
    return p


# is_available is false with no env and makes no network call
Stub.requests = []
real_urlopen = urllib.request.urlopen
urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network call"))
try:
    bare = plugin.LamplighterProvider()
    check("is_available false with no env and no network call", bare.is_available() is False and not Stub.requests)
except AssertionError as exc:
    check("is_available false with no env and no network call", False, str(exc))
finally:
    urllib.request.urlopen = real_urlopen

# prefetch: at most 5 memories, 3 bodies, each once per session
p = fresh()
first = p.prefetch(QUERY)
check("prefetch injects at most 5 memories", all(("[m%d]" % i) in first for i in range(1, 6)) and first.count("[m") == 5)
check("prefetch injects at most 3 bodies", first.count("\n## ") + first.startswith("## ") == 3 and "Body 4" not in first)
check("prefetch sends the bearer key and a limit of 5",
      Stub.requests[0][3] == "Bearer lampl_test" and Stub.requests[0][2]["limit"] == 5)
check("prefetch injects each memory once per session", p.prefetch(QUERY + " again") == "")
p.initialize("s2")
check("a new session injects the memories again", "[m1]" in p.prefetch(QUERY))

# fails open on timeout and on HTTP 500
os.environ["LAMPL_PUSH_TIMEOUT"] = "0.3"
p = fresh("slow")
started = time.monotonic()
check("prefetch returns '' on timeout", p.prefetch(QUERY) == "" and time.monotonic() - started < 1.5)
del os.environ["LAMPL_PUSH_TIMEOUT"]
p = fresh("500")
check("prefetch returns '' on HTTP 500", p.prefetch(QUERY) == "")
n = len(Stub.requests)
Stub.mode = "ok"
check("circuit breaker skips the server after a failure", p.prefetch(QUERY + " second") == "" and len(Stub.requests) == n)

# tool schemas
names = [t["name"] for t in fresh().get_tool_schemas()]
check("tool schemas are recall, store, get, link, related with no delete",
      names == ["recall", "store", "get", "link", "related"] and not any("delete" in n for n in names))
p = fresh()
out = json.loads(p.handle_tool_call("store", {"title": "t", "body": "b"}))
check("store tool posts a memory", out.get("id") == "new1" and Stub.requests[-1][2]["project"] == "general")
check("an unknown tool such as delete is refused", "error" in json.loads(p.handle_tool_call("delete", {"id": "x"})))

# sync_turn stores nothing
p = fresh()
p.sync_turn("user text", "assistant text", session_id="s1")
check("sync_turn makes no request", not Stub.requests)

# plugin.yaml parses
meta = {}
with open(os.path.join(HERE, "plugin.yaml")) as fh:
    for line in fh:
        if line.strip() and not line.startswith("#"):
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip().strip('"')
try:
    import yaml
    meta = yaml.safe_load(open(os.path.join(HERE, "plugin.yaml")))
except ImportError:
    pass
check("plugin.yaml parses", meta.get("name") == "lamplighter" and bool(meta.get("version")) and bool(meta.get("description")))

server.shutdown()
if failures:
    print("\n%d failed: %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)

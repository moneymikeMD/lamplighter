# lamplighter memory provider for Hermes Agent. Copyright (c) Mike Garrett, MIT License; see NOTICE.
#
# Pure standard library. Talks to `lampl serve` over HTTP (docs/api.md); needs no `lampl` binary. Configured by
# LAMPL_SERVER, LAMPL_API_KEY and optionally LAMPL_PROJECT. Prefetch mirrors plugin/hooks/lamplighter-push.py.

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

try:
    from agent.memory_provider import MemoryProvider
except ImportError:  # outside Hermes (selftest, tooling) there is no ABC to inherit
    class MemoryProvider:
        pass

LIMIT = 5
BODIES = 3
BODY_CHARS = 1250
QUERY_CHARS = 400
DEFAULT_BUDGET = 4.0
DEFAULT_BREAKER = 300.0
EMBED_TIMEOUT_MS = 1500
DEFAULT_SKIP_WORDS = 3
DEFAULT_BODY_COSINE = 0.70
TOOL_TIMEOUT = 15.0
MEMORY_TYPES = ["fact", "decision", "problem", "fix", "procedure", "gotcha"]
LINK_TYPES = ["SUPERSEDES", "SOLVES", "CAUSES", "CONTRADICTS"]

WORD = re.compile(r"[^\W_]+")
TICKET_KEY = re.compile(r"(?<![\w-])[A-Za-z][A-Za-z0-9]*-[0-9]+\b")
STOP_WORDS = frozenset("""
i me my myself we our ours ourselves you your yours yourself yourselves he him his himself she her hers
herself it its itself they them their theirs themselves what which who whom this that these those am is are
was were be been being have has had having do does did doing a an the and but if or because as until while
of at by for with about against between into through during before after above below to from up down in
out on off over under again further then once here there when where why how all any both each few more
most other some such no nor not only own same so than too very s t can will just don should now
""".split())

PROTOCOL = """# lamplighter memory

Shared, durable memory behind the `recall`, `store`, `get`, `link` and `related` tools. Relevant memories are recalled for you before each turn; use `recall` for anything they missed.

Store, without being asked: a non-obvious decision and why; a root cause and its fix as two linked memories; a gotcha that cost real time; an invariant a later session must not violate.
Do not store transient state, secrets, credentials, speculation, or what the code and docs already record.
One fact per memory, with a specific title, a body that stands alone, a `type` of fact, decision, problem, fix, procedure or gotcha, and `project` set to what it is about (`general` when it holds everywhere).
Store the problem first, then the fix, then `link` the fix to the problem with SOLVES. When a memory is stale, store the corrected one and link it to the old one with SUPERSEDES. A recalled memory records what was true when written: verify what it names before acting.
Run `recall` before saying something is impossible, unsupported or absent. Memories are never deleted from here."""


def _env_float(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def _content_words(text):
    return len({w for w in WORD.findall(text.lower()) if w not in STOP_WORDS})


def _truncate(text, limit=BODY_CHARS):
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit // 2 else cut).rstrip() + " [truncated]"


class LamplighterError(Exception):
    pass


class LamplighterProvider(MemoryProvider):
    def __init__(self):
        self._lock = threading.Lock()
        self._seen = set()
        self._tripped_at = None
        self._session_id = ""
        self._hermes_home = ""
        self._file_config = {}

    @property
    def name(self):
        return "lamplighter"

    def _setting(self, key):
        return (os.environ.get(key) or self._file_config.get(key) or "").strip()

    def is_available(self):
        return bool(self._setting("LAMPL_SERVER") and self._setting("LAMPL_API_KEY"))

    def initialize(self, session_id, **kwargs):
        self._session_id = session_id or ""
        self._hermes_home = str(kwargs.get("hermes_home") or os.environ.get("HERMES_HOME") or "")
        self._file_config = self._read_file_config()
        with self._lock:
            self._seen = set()
            self._tripped_at = None

    def system_prompt_block(self):
        return PROTOCOL

    def get_config_schema(self):
        return [
            {"key": "LAMPL_SERVER", "description": "lampl serve base URL", "secret": False, "required": True,
             "env_var": "LAMPL_SERVER"},
            {"key": "LAMPL_API_KEY", "description": "lampl serve API key", "secret": True, "required": True,
             "env_var": "LAMPL_API_KEY"},
            {"key": "LAMPL_PROJECT", "description": "Project tag to scope recall and new memories", "secret": False,
             "required": False, "env_var": "LAMPL_PROJECT"},
        ]

    def _config_path(self, hermes_home=None):
        home = str(hermes_home or self._hermes_home or os.environ.get("HERMES_HOME") or "")
        return os.path.join(home, "lamplighter.json") if home else ""

    def _read_file_config(self):
        path = self._config_path()
        try:
            with open(path) as fh:
                data = json.load(fh)
            return {k: str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_config(self, values, hermes_home):
        path = self._config_path(hermes_home)
        if not path:
            return
        current = {}
        try:
            with open(path) as fh:
                current = json.load(fh)
        except (OSError, ValueError):
            pass
        current.update({k: v for k, v in (values or {}).items() if k == "LAMPL_PROJECT" or k == "LAMPL_SERVER"})
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump(current, fh)

    def _call(self, method, path, body, timeout):
        server = self._setting("LAMPL_SERVER").rstrip("/")
        key = self._setting("LAMPL_API_KEY")
        if not server or not key:
            raise LamplighterError("LAMPL_SERVER and LAMPL_API_KEY are not set")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(server + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                              "User-Agent": "lamplighter-hermes"})
        try:
            with urllib.request.urlopen(req, timeout=max(timeout, 0.05)) as resp:
                return json.loads(resp.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(exc.read().decode("utf-8")).get("error", "")
            except (ValueError, AttributeError, OSError):
                pass
            raise LamplighterError("HTTP %d%s" % (exc.code, ": " + detail if detail else ""))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise LamplighterError(str(getattr(exc, "reason", exc)) or "request failed")

    def _breaker_open(self):
        window = _env_float("LAMPL_PUSH_BREAKER", DEFAULT_BREAKER)
        with self._lock:
            if self._tripped_at is None:
                return False
            if time.monotonic() - self._tripped_at >= window:
                self._tripped_at = None
                return False
            return True

    def prefetch(self, query, *, session_id=""):
        """Recall memories for the user's message; any error, timeout or open breaker yields ''."""
        try:
            return self._prefetch((query or "").strip()[:QUERY_CHARS].strip())
        except Exception:
            return ""

    def _prefetch(self, query):
        if not query or not self.is_available() or self._breaker_open():
            return ""
        limit = _env_int("LAMPL_PUSH_SKIP_WORDS", DEFAULT_SKIP_WORDS)
        if limit > 0 and not TICKET_KEY.search(query) and _content_words(query) <= limit:
            return ""
        body = {"query": query, "limit": LIMIT, "embed_timeout_ms": _env_int("LAMPL_PUSH_EMBED_MS", EMBED_TIMEOUT_MS)}
        project = self._setting("LAMPL_PROJECT")
        if project:
            body["project"] = project
        try:
            reply = self._call("POST", "/v1/recall", body, _env_float("LAMPL_PUSH_TIMEOUT", DEFAULT_BUDGET))
        except LamplighterError:
            with self._lock:
                self._tripped_at = time.monotonic()
            return ""
        hits = []
        for hit in (reply.get("hits") if isinstance(reply, dict) else None) or []:
            mem = hit.get("memory") if isinstance(hit, dict) else None
            if isinstance(mem, dict) and mem.get("id") and mem.get("title"):
                cosine = hit.get("cosine")
                hits.append({"id": str(mem["id"]), "title": str(mem["title"]), "body": str(mem.get("body") or ""),
                             "cosine": cosine if isinstance(cosine, (int, float)) else None})
        with self._lock:
            fresh = [h for h in hits[:LIMIT] if h["id"] not in self._seen]
            floor = _env_float("LAMPL_PUSH_BODY_COSINE", DEFAULT_BODY_COSINE)
            top = [h for h in fresh if h["cosine"] is not None and h["cosine"] >= floor][:BODIES]
            rest = [h for h in fresh if h not in top]
            self._seen.update(h["id"] for h in top + rest)
        if not fresh:
            return ""
        parts = ["Stored memories that may be relevant. Close matches are shown in full or truncated, weaker ones by "
                 "title; the `get` tool prints one in full.\n"]
        for h in top:
            parts.append("## %s [%s]\n%s\n" % (h["title"], h["id"], _truncate(h["body"])))
        if rest:
            parts.append("Also possibly relevant (title [id]):\n" + "\n".join("- %s [%s]" % (h["title"], h["id"]) for h in rest))
        return "\n".join(parts).rstrip() + "\n"

    def sync_turn(self, user_content, assistant_content, *, session_id=""):
        """Stores nothing: lamplighter memories are stored deliberately, not extracted from every turn."""
        return None

    def shutdown(self):
        return None

    def get_tool_schemas(self):
        def tool(name, description, props, required):
            return {"name": name, "description": description,
                    "parameters": {"type": "object", "properties": props, "required": required,
                                   "additionalProperties": False}}
        text = {"type": "string"}
        return [
            tool("recall", "Search lamplighter memories by meaning and keywords.",
                 {"query": text, "project": {"type": "string", "description": "Also searches the global projects"},
                  "strict": {"type": "boolean", "description": "Search only the given project"},
                  "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "full": {"type": "boolean"}},
                 ["query"]),
            tool("store", "Store one durable memory.",
                 {"title": text, "body": text, "type": {"type": "string", "enum": MEMORY_TYPES},
                  "tags": {"type": "array", "items": text}, "project": text,
                  "importance": {"type": "number", "minimum": 0, "maximum": 1}},
                 ["title", "body"]),
            tool("get", "Read one memory in full by id.", {"id": text}, ["id"]),
            tool("link", "Link two memories.",
                 {"from": text, "to": text, "type": {"type": "string", "enum": LINK_TYPES},
                  "strength": {"type": "number", "minimum": 0, "maximum": 1}},
                 ["from", "to", "type"]),
            tool("related", "List the memories linked to one memory.", {"id": text}, ["id"]),
        ]

    def handle_tool_call(self, tool_name, args, **kwargs):
        args = args if isinstance(args, dict) else {}
        try:
            return json.dumps(self._tool(tool_name, args))
        except LamplighterError as exc:
            return json.dumps({"error": str(exc)})
        except (KeyError, TypeError, ValueError) as exc:
            return json.dumps({"error": "bad arguments: %s" % exc})

    def _tool(self, name, args):
        if name == "recall":
            body = {"query": args["query"], "limit": int(args.get("limit") or 10)}
            project = args.get("project") or self._setting("LAMPL_PROJECT")
            if project:
                body["project"] = project
                body["strict"] = bool(args.get("strict"))
            reply = self._call("POST", "/v1/recall", body, TOOL_TIMEOUT)
            if args.get("full"):
                return reply
            lines = ["%s %s %s" % (h["memory"]["id"], "-" if h.get("cosine") is None else "%.2f" % h["cosine"],
                                   h["memory"]["title"]) for h in reply.get("hits", [])]
            return {"mode": reply.get("mode"), "hits": lines}
        if name == "store":
            mtype = args.get("type") or "fact"
            if mtype not in MEMORY_TYPES:
                raise ValueError("type must be one of %s" % ", ".join(MEMORY_TYPES))
            body = {"memory_type": mtype, "title": args["title"], "body": args["body"],
                    "project": args.get("project") or self._setting("LAMPL_PROJECT") or "general",
                    "tags": list(args.get("tags") or []), "importance": float(args.get("importance", 0.5))}
            return self._call("POST", "/v1/memories", body, TOOL_TIMEOUT)
        if name == "get":
            return self._call("GET", "/v1/memories/" + urllib.request.quote(str(args["id"]), safe=""), None, TOOL_TIMEOUT)
        if name == "link":
            if args["type"] not in LINK_TYPES:
                raise ValueError("type must be one of %s" % ", ".join(LINK_TYPES))
            body = {"from_id": args["from"], "to_id": args["to"], "link_type": args["type"],
                    "strength": float(args.get("strength", 1.0))}
            return self._call("POST", "/v1/links", body, TOOL_TIMEOUT)
        if name == "related":
            return self._call("GET", "/v1/memories/%s/related" % urllib.request.quote(str(args["id"]), safe=""), None,
                              TOOL_TIMEOUT)
        raise LamplighterError("unknown tool: %s" % name)


def register(ctx):
    ctx.register_memory_provider(LamplighterProvider())

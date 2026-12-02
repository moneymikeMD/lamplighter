# lampl serve HTTP API

`lampl serve` is the only process that holds the database password and the embedder. Clients speak JSON over HTTP with a per-client API key. The server runs pending migrations on start and refuses to start if the database schema is newer than the build understands.

## Versioning

Every response, including errors and `/health`, carries `X-Lampl-Api-Version: <integer>`. The integer is `API_VERSION` in `crates/lampl/src/serve/mod.rs`. It is bumped by hand on any breaking change under `/v1` and has no relation to the crate semver, because breaking changes ship as `feat:` under the workspace version cap. Additive changes (new fields, new endpoints) do not bump it.

## Authentication

`Authorization: Bearer lampl_<64 hex>` on everything under `/v1` and on `/health`; a missing or unknown key is `401` with `WWW-Authenticate: Bearer` and no details. The only open endpoint is `GET /livez`, which answers `{"status": "alive"}` and says nothing about the store or embedder.

Keys are managed with the keys file named by `--keys-file` or `$LAMPL_KEYS_FILE`:

```
lampl serve keys add <client> [--read P,..|*] [--write P,..|*] [--delete]   # prints the key once; stores only its SHA-256
lampl serve keys list                                                        # client names and scopes
lampl serve keys revoke <client>                                             # that client alone loses access
```

The file holds `<client> <sha256-hex> [read=<projects|*>] [write=<projects|*>] [delete=yes|no]` lines (`#` comments allowed, created owner-only; the server refuses to start if the file is
readable by group or others). The running server re-reads it within a second of a change, so adding or revoking needs no restart; a malformed or unreadable edit fails closed: every keyed request gets 401 and `/health` answers 503 until the file is fixed (a revoke must take effect). The server will not start with no keys file or an empty one.

### Key scopes

A line with no options is an **unscoped** key: it reads and writes every project and may delete, exactly as before scopes existed, so existing keys need no change. A line with any option is
**scoped**, and what it omits is denied: `read=` and `write=` take a comma-separated project list or `*` for every project, an omitted `read` or `write` means no project, and `delete` is `no` unless
the line says `delete=yes`. `lampl serve keys add` with no scope flag writes an unscoped line; with `--read`, `--write` or `--delete` it writes a scoped one. `keys list` prints each client with
`unscoped` or its options. An unknown, repeated or empty option, a project name with whitespace, `=` or `#`, or `*` mixed with project names makes the line malformed, which fails closed like any
other malformed keys file: the server refuses to start, or a running server refuses every key until the file is fixed.

The server enforces the scope on every request:

| Endpoint | Needs |
| --- | --- |
| `GET /v1/memories/{id}`, `GET /v1/memories/{id}/related` | the memory's project in `read`; related memories outside it are left out |
| `GET /v1/memories`, `GET /v1/export` | only memories in `read` are listed; export carries only links whose both ends are readable |
| `POST /v1/recall` | the searched projects, including the server's global projects, are cut to `read`; without `project` it searches every readable project |
| `POST /v1/memories` | the body's `project` in `write` |
| `POST /v1/links` | both memories readable and in `write` |
| `DELETE /v1/memories/{id}` | `delete=yes`, and the memory readable and in `write` |
| `POST /v1/import` | `read=*` and `write=*`: an import's skip counts would reveal which ids exist |

A write outside the scope answers `403` with `{"error": "forbidden"}` and no detail. A memory outside the read scope answers `404` with the same body as an id that does not exist, so a scoped key
cannot tell whether it exists. `/health` and `POST /v1/embed/retry-failed` accept any valid key. A key that reads every project, writes only its own and cannot delete:

```
lampl serve keys add hermes --read '*' --write assistant
```

## Configuration

| Flag | Environment | Default |
| --- | --- | --- |
| `--database-url` | `LAMPL_DATABASE_URL` | required |
| `--keys-file` | `LAMPL_KEYS_FILE` | required |
| `--listen` | | `127.0.0.1:7878` |
| `--embed-endpoint`, `--embed-endpoint-kind openai\|ollama`, `--embed-model`, `--fetch-tokenizer` | `LAMPL_EMBED_API_KEY` (endpoint bearer) | in-process Qwen3-Embedding-0.6B |
| `--min-coverage` | | `0.95` |
| `--embed-interval-secs` | | `5` |

If the in-process model weights are missing the server still starts, reports `degraded`, and serves full-text recall.

## Endpoints

Errors are `{"error": "<message>"}` with the matching status.

### `GET /livez`

Open, no details: `{"status": "alive"}`. Process liveness only; it proves nothing about the store.

### `GET /health` (API key required)

```json
{
  "status": "ok",
  "degraded": false,
  "degraded_reasons": [],
  "api_version": 1,
  "schema_version": 1,
  "embed_mode": "in-process",
  "embed_model": "Qwen/Qwen3-Embedding-0.6B",
  "embed_truncation": null,
  "embed_digest": "sha256:...",
  "store": {"host": "10.0.0.5", "port": 5432, "database": "lampl"},
  "embedder_available": true,
  "embedder_error": null,
  "memory_count": 0,
  "embedded_count": 0,
  "embed_failed_rows": 0,
  "embed_failed": [],
  "embed_retry_every_secs": 600,
  "embed_next_retry_at": "2026-11-09T12:10:00Z",
  "vector_coverage": 1.0,
  "min_coverage": 0.95
}
```

`embed_truncation` is how an endpoint embedder cuts input before sending it: `tokens:512` (exact, Qwen3 tokenizer cached) or `chars:1500` (approximate fallback; `lampl serve --fetch-tokenizer` makes it exact). It is `null` in in-process mode, which cuts at 512 tokens itself, and the approximate mode is not a degraded condition. `status` is `ok` only when `degraded` is false. `/health` probes the embedder itself (a recorded outcome younger than 500 ms is reused; a probe that hangs counts as failed after 5 s), so it cannot report a stale ok. `embed_failed_rows` counts rows the embedder rejected; they are skipped, retried every ten minutes, and keep the store degraded. `embed_failed` lists up to 50 of them in id order as `{"id", "error", "failed_at"}`: the memory id, the embedder's last error for that row (cut to 200 characters) and when it failed; memory text never appears. `embed_retry_every_secs` is that interval and `embed_next_retry_at` (UTC, RFC 3339) is when the worker next re-queues failed rows; it does so at the first idle sweep after that time. `POST /v1/embed/retry-failed` re-queues them at once. `degraded` is true when the embedder probe failed (recall is then full-text only) or `vector_coverage` is below `min_coverage`. `vector_coverage` is rows embedded by the current model over all rows, and is `1.0` for an empty store, where `memory_count: 0` says so explicitly. `503` with `status: "unavailable"` when the database cannot be queried. Monitors need a key and should assert `degraded == false` and the coverage they expect, not just HTTP 200.

### `POST /v1/memories`

Body: `memory_type` (`fact`, `decision`, `problem`, `fix`, `procedure`, `gotcha`), `title`, `body`, `project`, optional `tags` (default `[]`), `importance` (0..1, default 0.5). Returns `201` with the memory once the row is written; the vector is added later by the background worker, so `embedding_model` is `null` at first.

### `GET /v1/memories/{id}`

The memory, including superseded ones. `404` if unknown or outside the key's read scope.

### `DELETE /v1/memories/{id}`

Permanently removes the memory, its vector and every link to or from it, in one transaction, and answers `200` with `{"id": "<id>", "links_removed": <n>}`. The memories at the other end of
those links are kept; only the links go. `404` if the id is unknown or outside the key's read scope, so deleting the same id twice reports not found the second time; `403` for a key without `delete=yes` or
without the memory's project in its write scope. There is no undo: export first if you may want it back.

Each deletion writes one `info` line to the server log, `memory deleted` with the `id`, the `client` (the key's name in the keys file) and `links_removed`; the title and body are never logged,
so deleting a leaked secret does not copy it into the log. Delete is for mistakes: a test row, an import duplicate, a secret. To retire a memory that was once true, link its replacement to it
with `SUPERSEDES` instead, which keeps it reachable by id and out of recall. Delete is not an MCP tool, so an agent cannot remove memories through the plugin.

### `GET /v1/memories?project=&limit=&after=`

Memories in id order (id is time-ordered), all of them including superseded. `limit` 1..=1000 (default 50). Returns `{"memories": [...], "next_after": "<id>"|null`}; pass `next_after` as `after` for the next page.

### `POST /v1/recall`

Body: `query`, optional `project` (searches that project plus the server's global projects, `general` unless `--global-project` says otherwise), `strict` (default `false`; with `project`, search that project alone), `limit` (1..=100, default 10), `embed_timeout_ms` (give up embedding the query after this long and answer full-text only; additive, the API version is unchanged). Returns `{"mode": "hybrid"|"full-text", "hits": [{"memory", "score", "cosine", "coverage"}]}`. Hybrid full-text plus vector ranking (the vector arm compares only rows embedded by the current model digest; rows from another model fall back to full-text until re-embedded) with reciprocal-rank fusion and the relevance floor; superseded memories are excluded. `mode` is `full-text` when the embedder is unavailable, and rows not yet embedded are still found through full-text.

`strict` and the global projects were added without an API version bump: a request without `project` is unchanged, and one with it gains the global projects' memories in its candidates.

### `POST /v1/links`

Body: `from_id`, `to_id`, `link_type` (`SUPERSEDES`, `SOLVES`, `CAUSES`, `CONTRADICTS`), optional `strength` (0..1, default 1). `201` with the link; `400` for a self link or unknown type, `404` for an unknown memory.

### `POST /v1/embed/retry-failed`

No body. Puts every row in `embed_failed` back in the queue, so the next background sweep (within `--embed-interval-secs`) tries them again with no restart, and restarts the ten-minute retry clock. Returns `{"retried": <rows re-queued>, "next_retry_at": "<RFC 3339>"}`. Any valid key may call it: it only clears the skip list, and a row that still fails is listed again after that sweep. `lampl doctor --retry-failed` calls it. Added without an API version bump.

### `GET /v1/memories/{id}/related`

`[{"direction": "outgoing"|"incoming", "link": {...}, "memory": {...}}]`, superseded memories included.

### `GET /v1/export?project=&vectors=true`

`application/x-ndjson`, streamed in pages: a `{"kind": "header", "format": "lampl-export", "format_version", "api_version", "embed_model", "embed_digest"}` line, one `{"kind": "memory", ...}` line per memory in id order, one `{"kind": "link", ...}` line per link, then `{"kind": "end", "memories", "links"}` so a reader can tell a complete export from a cut-off one. Each memory carries `vector` (1024 floats) with its `embedding_model` and `embedding_digest` when it has been embedded; `vectors=false` omits them.

The export framing (header line, per-memory `vector`, end marker) arrived before the first release, so `API_VERSION` was not bumped for it. `project` exports only links whose both ends are in the exported set.

### `POST /v1/import`

Body: the NDJSON produced by export (up to 256 MiB); header and end lines are ignored. Atomic: any bad line or a link to an unknown memory is `400` and nothing is written. A `vector` must have 1024 values and come with `embedding_model` and `embedding_digest`; it is stored as given, and the background worker re-embeds rows whose digest differs from the server's. Existing ids and links are skipped, so re-importing is safe. Returns `{"memories_imported", "memories_skipped", "links_imported", "links_skipped"}`. Rows without a vector are embedded by the background worker.

## Background embedding

A tokio task claims rows with no vector, or a vector from a different model digest, in batches of 16: a short transaction marks them with a 5-minute lease (`FOR UPDATE SKIP LOCKED`), the embedder runs with no transaction open, and a second short transaction writes the vectors, so a crash leaves rows reclaimable once the lease lapses. It embeds them (if a batch fails while the embedder is otherwise healthy, rows are retried one by one and only the rejected rows are skipped) with the configured embedder and writes the vectors. A row the embedder still rejects goes on an in-memory skip list with its error, shown in `/health`; the list is cleared every 10 minutes (at the first idle sweep after that), or at once by `POST /v1/embed/retry-failed`, and is empty after a restart. It sweeps every `--embed-interval-secs`, replacing memorygraph's hourly reindex timer. While idle it probes the embedder every 60 s (every sweep while unhealthy) so `/health` tracks reality.

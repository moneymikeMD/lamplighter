# Hermes Agent

`hermes/lamplighter/` is a Hermes Agent MemoryProvider plugin: Hermes recalls lamplighter memories before each model call and gets the `recall`, `store`, `get`, `link` and `related` tools. It uses the HTTP API in [api.md](api.md) with the Python standard library, so the Hermes container needs no `lampl` binary.

## Delivery

The plugin is a path in the repo, shipped at each release tag `lamplighter--v<version>`. Copy `hermes/lamplighter/` from that tag (the tag's tarball) to `$HERMES_HOME/plugins/lamplighter/`; in the `nousresearch/hermes-agent` container that is `/opt/data/plugins/lamplighter/`. `hermes/lamplighter/README.md` has the commands.

## Configuration

| Setting | Purpose |
| --- | --- |
| `LAMPL_SERVER` | Base URL of `lampl serve` |
| `LAMPL_API_KEY` | A key from `lampl serve keys add <client>`; a full key, since scoped keys are a later change |
| `LAMPL_PROJECT` | Optional; scopes recall (plus the global projects) and defaults the project of new memories, else `general` |

Hermes activates a user plugin only through `memory.provider: lamplighter` in `config.yaml`; a bundled provider of the same name wins a clash. Switch Hermes' built-in memory off with `memory.memory_enabled: false` and `memory.user_profile_enabled: false`. Keep the `memory` toolset enabled: without it Hermes silently withholds the provider's tools and system prompt block (`agent/memory_manager_tools.py`).

## Behaviour

Prefetch mirrors `plugin/hooks/lamplighter-push.py`: it recalls for the user's message, injects at most 5 memories and at most 3 bodies, each memory once per session, within a time budget, and a failure opens a circuit breaker. It always fails open: an error, a timeout or an open breaker returns an empty string and Hermes carries on without memories. Messages of three or fewer content words (unless they name a ticket key) are skipped. Hermes wraps the result in `<memory-context>` itself.

`sync_turn` stores nothing: memories are stored deliberately through the `store` tool, guided by the storage protocol in the provider's system prompt block. There is no delete tool; delete stays a CLI operation (see [api.md](api.md)).

The tuning variables are the Claude Code plugin's: `LAMPL_PUSH_TIMEOUT`, `LAMPL_PUSH_BREAKER`, `LAMPL_PUSH_BODY_COSINE`, `LAMPL_PUSH_SKIP_WORDS` and `LAMPL_PUSH_EMBED_MS`.

## Tests

`python3 hermes/lamplighter/selftest.py` runs in CI. It needs no Hermes install.

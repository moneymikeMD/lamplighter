# lamplighter for Hermes Agent

A MemoryProvider plugin that gives Hermes Agent (tested against NousResearch/hermes-agent `v0.23.5`) lamplighter's shared memory in place of its own. Pure Python standard library; it talks to `lampl serve` over HTTP and needs no `lampl` binary. See `docs/hermes.md` for the full setup.

## Install

Copy this directory from a release tag into the Hermes data directory:

```bash
curl -fsSL https://github.com/moneymikeMD/lamplighter/archive/refs/tags/lamplighter--v<version>.tar.gz \
  | tar -xz --strip-components=2 -C "$HERMES_HOME/plugins" --wildcards '*/hermes/lamplighter'
```

The result is `$HERMES_HOME/plugins/lamplighter/` holding `plugin.yaml` and `__init__.py` (`/opt/data/plugins/lamplighter/` in the `nousresearch/hermes-agent` container).

## Configure

Environment: `LAMPL_SERVER` (the `lampl serve` URL), `LAMPL_API_KEY`, and optionally `LAMPL_PROJECT` (scopes recall and new memories). In Hermes' `config.yaml`:

```yaml
memory:
  provider: lamplighter
  memory_enabled: false
  user_profile_enabled: false
```

Keep the `memory` toolset enabled, or Hermes withholds the provider's tools and prompt block.

## Behaviour

`prefetch` recalls for each user message: at most 5 memories, at most 3 with their body, each memory once per session, a 4 second budget, a 5 minute circuit breaker, and an empty string on any failure. Tools: `recall`, `store`, `get`, `link`, `related`; there is no delete. `sync_turn` stores nothing.

Tuning, shared with the Claude Code plugin: `LAMPL_PUSH_TIMEOUT`, `LAMPL_PUSH_BREAKER`, `LAMPL_PUSH_BODY_COSINE`, `LAMPL_PUSH_SKIP_WORDS`, `LAMPL_PUSH_EMBED_MS`.

## Test

`python3 hermes/lamplighter/selftest.py` runs against a stub server and a stand-in for the MemoryProvider ABC; it needs no Hermes install.

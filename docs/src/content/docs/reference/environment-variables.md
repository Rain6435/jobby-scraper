---
title: Environment variables
description: Every environment variable the scraper reads.
---

All are optional. They can be exported or put in a `.env` file at the repo root (copy [`.env.example`](https://github.com/Rain6435/jobby-scraper/blob/main/.env.example)).

| Variable | Used by | Description |
| -------- | ------- | ----------- |
| `ANTHROPIC_API_KEY` | AI helpers | Anthropic API key. Tried first for company blurbs. |
| `ANTHROPIC_AUTH_TOKEN` | AI helpers | Alternative to the API key, e.g. a Claude Code OAuth token. The API key wins if both are set. |
| `OLLAMA_API_KEY` | AI helpers | One or more comma-separated Ollama Cloud keys. Fallback provider, with automatic rotation when a key hits its usage limit. |
| `OLLAMA_API_ENDPOINT` | AI helpers | Ollama base URL. Default `https://ollama.com`; override for a self-hosted Ollama. |
| `OLLAMA_KEY_ROTATION_STATE_FILE` | AI helpers | Where key-exhaustion state is stored. Default `../data/ollama_key_rotation.json` when nested in the parent pipeline, else `.ollama_key_rotation.json`. |
| `LLM_PROVIDER` | AI helpers | `anthropic` or `ollama` to use only that provider; `auto` or unset for the fallback order. |
| `USAJOBS_API_KEY` | `usajobs` board | Free key from [developer.usajobs.gov](https://developer.usajobs.gov/). Without it the board contributes no jobs. |
| `USAJOBS_USER_AGENT` | `usajobs` board | The email address registered with that key. |
| `LOG_LEVEL` | `scraper.main` | `DEBUG`, `INFO` (default), `WARNING` or `ERROR`. `--verbose` overrides it with `DEBUG`. |
| `SCRAPER_SQLITE_CACHE_KIB` | `scraper.db` | SQLite page cache per connection, in KiB. Default `64000`. Lower it on small instances; see [Reliability and performance](/jobby-scraper/concepts/reliability-and-performance/#running-on-a-small-instance). |
| `SCRAPER_WORKDAY_DC_CONCURRENCY` | `workday` board | Most requests in flight at once to one Workday data centre (`wd1`, `wd5`, ...), across all its companies. Default `8`. See [Workday's security check](/jobby-scraper/concepts/reliability-and-performance/#workdays-security-check). |
| `SCRAPER_WORKDAY_DC_PAUSE_S` | `workday` board | Seconds requests to a data centre wait after it answers with a security check. Default `20`. |
| `SCRAPER_WORKDAY_BLOCK_BUDGET_S` | `workday` board | Seconds one company may spend waiting out security-check pauses before it fails for now (and is retried at the end of the batch). Default `75`. |

The scrape itself makes no AI calls, so only `USAJOBS_*`, `LOG_LEVEL`, `SCRAPER_SQLITE_CACHE_KIB` and `SCRAPER_WORKDAY_*` affect a normal run.

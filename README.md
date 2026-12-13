# Prism LLM Gateway

Prism is a production-minded, offline LLM gateway capstone. It exposes one OpenAI-compatible chat-completions API in front of multiple providers and adds virtual-key authentication, model allowlists, rate limits, monthly budgets, retries, failover, automatic difficulty routing, tenant-scoped semantic caching, persistent usage metering, request logs, and a lightweight operations console.

The implementation uses Python's standard library only. The supplied mock providers make the demo run locally without paid services or external API keys.

## Features

- OpenAI-compatible POST /v1/chat/completions.
- Non-streaming and token-by-token SSE streaming.
- Alpha and Beta provider adapters.
- Stable aliases: fast, smart, and auto.
- Virtual-key authentication using the seeded keys.
- Per-key model allowlists, requests-per-minute limits, and monthly budgets.
- Exponential retry and ordered provider failover.
- Offline difficulty routing evaluated against 20 labeled cases.
- Per-key semantic response caching with paraphrase matching.
- Provider-reported token accounting and price-table cost calculation.
- Persistent SQLite usage records, request logs, and cache entries.
- HTML operations console and JSON admin APIs.

## Repository layout

~~~text
prism_gateway.py                 Gateway, persistence, routing, cache, and console
data/model_pricing.json          Input/output prices per provider model
data/seed_keys.json              Seed tenants, limits, budgets, and cache settings
data/gateway_config.sample.json  Providers, aliases, and retry configuration
scripts/mock_provider.py         Local OpenAI-compatible mock provider
scripts/smoke_test.py            Contract and behavior smoke test
scripts/load_test.py             Concurrent rate-limit and accounting test
scripts/routing_eval.py          Offline auto-router evaluation
scripts/stream_demo.py           Simple progressive streaming demo
scripts/validate_pack.py         Seed/config consistency check
tests/test_gateway.py            Unit tests for core gateway logic
docs/API_CONTRACT.md              API contract
docs/DATA_MODEL.md                Entity and persistence expectations
docs/VERIFICATION_REPORT.md       Recorded verification results
~~~

## Requirements

- Python 3.9 or newer.
- VS Code is recommended but not required.
- No third-party Python packages are required.

## Setup in VS Code

Open this repository folder in VS Code:

~~~text
C:/Users/navee/Documents/Codex/2026-12-13/referenced-chatgpt-conversation-this-is-an/work/prism-capstone
~~~

Select a Python 3.9+ interpreter with Python: Select Interpreter.

Open three terminals in the repository root.

Terminal 1 — Alpha provider:

~~~powershell
python scripts/mock_provider.py --port 9001 --name alpha
~~~

Terminal 2 — Beta provider:

~~~powershell
python scripts/mock_provider.py --port 9002 --name beta
~~~

Terminal 3 — Prism gateway:

~~~powershell
python prism_gateway.py --host 127.0.0.1 --port 18081
~~~

The default gateway port is 8080. The examples use 18081 because it is commonly available on Windows development machines. The default database is data/prism.db.

Optional configuration:

~~~powershell
python prism_gateway.py --host 127.0.0.1 --port 18081 --db data/demo.db --upstream-timeout 2
~~~

Environment variables are also supported: PRISM_HOST, PRISM_PORT, PRISM_DB, and PRISM_UPSTREAM_TIMEOUT_SECONDS.

Check health:

~~~powershell
Invoke-RestMethod http://127.0.0.1:18081/health
~~~

Expected response:

~~~json
{"status": "ok", "service": "prism"}
~~~

## Seed keys

The gateway preserves the exact values from data/seed_keys.json.

| Team | Virtual key | Allowed models | RPM | Monthly budget | Cache |
|---|---|---|---:|---:|---|
| search | prism-sk-search-1a2b3c | fast | 60 | $50 | enabled |
| research | prism-sk-research-4d5e6f | fast, smart, auto | 300 | $500 | disabled |
| free-tier | prism-sk-free-7g8h9i | fast | 10 | $5 | enabled |
| budget-demo | prism-sk-budget-demo-0j1k2l | fast | 60 | $0.00001 | disabled |

These are demonstration credentials only. Replace them with securely generated keys before shared or production deployment.

## API documentation

### POST /v1/chat/completions

Authentication uses:

~~~http
Authorization: Bearer prism-sk-search-1a2b3c
Content-Type: application/json
~~~

Example request:

~~~json
{
  "model": "fast",
  "messages": [
    {"role": "user", "content": "What is a message queue?"}
  ]
}
~~~

Example response:

~~~json
{
  "id": "chatcmpl-example",
  "object": "chat.completion",
  "model": "alpha-small",
  "choices": [
    {
      "index": 0,
      "message": {"role": "assistant", "content": "..."},
      "finish_reason": "stop"
    }
  ],
  "usage": {
    "prompt_tokens": 8,
    "completion_tokens": 14,
    "total_tokens": 22
  }
}
~~~

Successful responses include:

| Header | Meaning |
|---|---|
| x-prism-provider | Provider and concrete model, such as alpha/alpha-small. |
| x-prism-cache | hit or miss. |
| x-prism-fallback | true only when a fallback served the request. |
| x-prism-cost-usd | Cost from provider usage and data/model_pricing.json. |

For streaming requests, x-prism-cost-usd is omitted because final usage arrives later. The gateway forwards SSE chunks as they arrive and records usage after data: [DONE].

Supported aliases:

- fast: alpha-small, then beta-small.
- smart: alpha-large, then beta-large.
- auto: classify the prompt, then select fast or smart.

### Errors

Errors use this shape:

~~~json
{
  "error": {
    "message": "Model 'smart' is not allowed for this key",
    "type": "model_not_allowed",
    "code": "model_not_allowed"
  }
}
~~~

| Condition | Status | Error type |
|---|---:|---|
| Missing or invalid key | 401 | authentication_error |
| Model not allowed | 403 | model_not_allowed |
| Unknown alias or model | 404 | not_found_error |
| RPM limit exceeded | 429 | rate_limit_exceeded |
| Monthly budget exhausted | 429 | budget_exceeded |
| All providers failed | 502 | upstream_error |

### Admin and operations APIs

These endpoints are unauthenticated for the local demo.

| Endpoint | Purpose |
|---|---|
| GET /health | Gateway health check. |
| GET /admin/usage?key=...&from=YYYY-MM-DD&to=YYYY-MM-DD | Usage, token, cost, and cache-hit totals. |
| GET /admin/logs?key=...&limit=50 | Newest request logs, including rejected requests. |
| GET /admin/cache/stats | Cache entries, hits, misses, and hit rate. |
| GET /admin/providers/health | Configured provider health snapshot. |
| GET / | HTML operations console. |

Open the console at http://127.0.0.1:18081/.

## Architecture

~~~text
OpenAI client
    |
    v
HTTP handler: auth, validation, request ID, error mapping
    |
    +--> locked sliding-window rate limiter
    +--> SQLite monthly budget check
    +--> alias resolver and auto difficulty router
    +--> per-key semantic cache lookup
    |
    v
Provider adapter: timeout, retries, ordered failover, streaming pass-through
    |
    +--> alpha mock provider
    +--> beta mock provider
    |
    v
SQLite: tenants, usage, request logs, cache entries
    |
    v
Ops console and admin APIs
~~~

The provider integration is isolated in ProviderAdapter, so the configured mock URLs can be replaced by another OpenAI-compatible provider.

## Routing design

The auto alias uses deterministic intent signals and never reads expected_tier from the evaluation data.

- Fast signals include lookup, extraction, conversion, translation, rewrite, and simple definitions.
- Smart signals include proofs, estimation, architecture, algorithm design, distributed-systems reasoning, migration planning, and complex comparisons.
- Prompt length is only a fallback signal, not the primary decision rule.

Every auto decision stores a human-readable route_reason in the request log.

Run the evaluation with:

~~~powershell
python scripts/routing_eval.py
~~~

## Retry and failover design

Aliases resolve to ordered provider/model chains:

~~~text
fast  -> alpha-small -> beta-small
smart -> alpha-large -> beta-large
~~~

Each provider attempt has a timeout. Transient errors are retried with configured backoff. If the primary remains unavailable, the next provider is attempted. The response sets x-prism-fallback: true and the request log records the fallback and retry count.

A provider can be taken down without restarting:

~~~powershell
Invoke-RestMethod -Uri http://127.0.0.1:9001/admin/config -Method Post -ContentType 'application/json' -Body '{"mode":"down"}'
~~~

Restore it with:

~~~powershell
Invoke-RestMethod -Uri http://127.0.0.1:9001/admin/config -Method Post -ContentType 'application/json' -Body '{"mode":"ok","latency_ms":0,"fail_rate":0}'
~~~

If a stream fails after data has already reached the client, Prism emits an SSE error event and closes the stream. It never silently splices two provider responses together.

## Cache scoping and semantic matching

The cache is keyed by both the virtual key and alias. A response cached for one tenant cannot be returned to another tenant.

The local matcher is a deterministic substitute for embeddings:

1. Normalize case and tokenize the prompt.
2. Remove common stop words and normalize a small synonym set.
3. Compare intent-token overlap against the tenant threshold.
4. Reject known conflicting intents, such as password reset versus two-factor reset.

Only successful non-streaming responses are cached. Streaming requests are intentionally not cached. Time-sensitive prompts containing words such as current or latest are also excluded.

Cache entries, hit counts, and response payloads persist in SQLite. A production deployment would add embeddings, TTLs, size limits, encryption, and a privacy policy.

## Persistence and concurrency decisions

- SQLite uses WAL mode so tenants, usage, logs, and cache entries survive restarts.
- A process-level re-entrant lock protects SQLite writes and usage increments.
- The RPM limiter uses a locked sliding window and avoids read-then-write over-admission within one process.
- Costs are calculated from provider-reported usage, never client-declared token counts.
- Monthly budget checks use committed spend before upstream work. Concurrent admitted requests can overshoot by their own final provider-reported costs.
- Rejected requests receive distinct log statuses such as rejected_auth, rejected_allowlist, rejected_rate_limit, or rejected_budget.

## Verification

Run:

~~~powershell
python -m unittest discover -s tests -v
python scripts/validate_pack.py
python scripts/routing_eval.py
python scripts/stream_demo.py --key prism-sk-search-1a2b3c
python scripts/smoke_test.py --url http://127.0.0.1:18081 --key prism-sk-search-1a2b3c --model fast
python scripts/load_test.py --url http://127.0.0.1:18081 --key prism-sk-free-7g8h9i --model fast --requests 30 --concurrency 10 --rpm-limit 10
~~~

The recorded results are in docs/VERIFICATION_REPORT.md:

- Unit tests: 5 passed.
- Pack validation: 4 priced models, 2 providers, 3 aliases, 4 tenants, 20 routing cases.
- Routing evaluation: 20/20 correct, accuracy 1.0.
- Smoke test: 18 passed, 0 warnings, 0 failed.
- Load test: 10 accepted, 20 rate-limited, zero over-admission.

## Demo workflow

1. Start Alpha, Beta, and the gateway.
2. Send a fast request with prism-sk-search-1a2b3c; show a cache miss and cost.
3. Repeat the question or send a supplied paraphrase; show a cache hit and zero cost.
4. Send an auto request with the research key; show a proof routed to smart.
5. Burst the free-tier key; show rate-limit errors in the console.
6. Use the budget-demo key twice; show the second request rejected with budget_exceeded.
7. Set Alpha to down; show Beta serving the request with x-prism-fallback: true.
8. Open the Ops Console and show usage, recent logs, and cache statistics.

## Limitations and production follow-ups

- The rate limiter is process-local and does not coordinate across multiple gateway instances.
- Admin endpoints are unauthenticated for the offline demo and must be protected before deployment.
- The semantic matcher is a deterministic token-intent substitute, not a learned embedding model.
- Token-per-minute enforcement, cache TTL/eviction, distributed storage, and real provider health windows are not implemented.
- Provider API keys are loaded from configuration for the mock demo; real deployments should use a secret manager.

## Repository status and commit guidance

Runtime databases, Python bytecode, and local provider logs are ignored by .gitignore. Review with:

~~~powershell
git status
git diff
git diff --check
~~~

The source changes are intentionally left uncommitted for review. When ready:

~~~powershell
git add README.md prism_gateway.py scripts/routing_eval.py tests docs/VERIFICATION_REPORT.md
git commit -m "Build Prism LLM gateway capstone"
~~~

Do not commit real provider credentials, generated databases, or local logs.

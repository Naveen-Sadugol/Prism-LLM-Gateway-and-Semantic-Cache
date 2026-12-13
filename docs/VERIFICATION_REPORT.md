# Prism Verification Report

These results were run locally on 2026-12-13 against Python 3.14, two supplied mock providers on ports 9001/9002, and the gateway on port 18080 because port 8080 was unavailable in the host environment.

## Automated checks

`python -m unittest discover -s tests -v`

```text
Ran 5 tests in 0.025s
OK
```

`python scripts/validate_pack.py`

```text
Pack OK:
  4 priced models, 2 providers, 3 aliases
  4 seed tenants, 14 sample requests, 20 routing eval cases
```

`python scripts/routing_eval.py` reported `20/20` correct and `accuracy: 1.0`. Every case had a recorded reason; the router uses intent signals and does not read `expected_tier`.

## Smoke test

`python scripts/smoke_test.py --url http://127.0.0.1:18080 --key prism-sk-search-1a2b3c --model fast`

```text
18 passed, 0 warnings, 0 failed
```

It verified non-streaming headers, progressive SSE chunks with `[DONE]`, invalid-key rejection, unknown-model errors, exact cache hits, both paraphrase pairs, and an unrelated cache miss.

## Load test and reconciliation

`python scripts/load_test.py --url http://127.0.0.1:18080 --key prism-sk-free-7g8h9i --model fast --requests 30 --concurrency 10 --rpm-limit 10`

```text
accepted (200):      10
rate limited (429):  20
prompt tokens:       120
completion tokens:   261
sum of cost headers: 0.000175 USD
Over-admission check OK: 10 accepted <= limit 10.
```

`GET /admin/usage?key=prism-sk-free-7g8h9i&from=2026-12-01&to=2026-12-31` returned:

```json
{"requests":10,"prompt_tokens":120,"completion_tokens":261,"cost_usd":0.0001746,"cache_hits":0}
```

The API totals reconcile with the accepted load-test requests and the cost-header sum within display rounding.

## Manual edge checks

- `auto` proof request: `alpha/alpha-large`, with a logged smart route reason.
- Alpha injected `mode=down`: request served by `beta/beta-large` with `x-prism-fallback: true`.
- Search key requesting `smart`: HTTP 403 with `model_not_allowed`.
- Budget-demo first request: HTTP 200; second request: HTTP 429 with `budget_exceeded`.

## Limitations

The rate limiter is process-local, admin endpoints are demo-only and unauthenticated, and the semantic matcher is a documented deterministic token-intent substitute rather than a learned embedding model. Streaming requests are passed through without buffering but are not cached. SQLite plus a process lock is appropriate for the single-instance capstone; a distributed deployment would need a shared rate-limit and usage store.

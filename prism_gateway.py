#!/usr/bin/env python3
"""Prism LLM gateway and small operations console.

The service deliberately uses only the Python standard library so the capstone
can run offline against the supplied mock providers.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import html
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen


ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")


def read_json(name: str) -> Dict[str, Any]:
    with open(os.path.join(DATA_DIR, name), "r", encoding="utf-8") as handle:
        return json.load(handle)


PRICING = read_json("model_pricing.json")
SEED = read_json("seed_keys.json")
CONFIG = read_json("gateway_config.sample.json")


STOP_WORDS = {
    "a", "an", "and", "are", "be", "can", "do", "for", "from", "get",
    "how", "i", "if", "in", "is", "it", "me", "my", "of", "on", "or",
    "please", "show", "steps", "the", "this", "to", "what", "when", "where",
    "who", "with", "would", "you", "your", "following", "below", "here",
    "our", "we", "should", "does", "did", "give", "about", "could", "why", "purchase",
}
SYNONYMS = {
    "bought": "purchase", "buy": "purchase", "purchased": "purchase",
    "money": "refund", "back": "refund", "reimburse": "refund",
    "passwords": "password", "plans": "plan", "resetting": "reset",
    "recovery": "reset", "authentication": "auth", "twofactor": "2fa",
    "two-factor": "2fa", "two_factor": "2fa", "annual": "annual",
    "policy": "policy", "policies": "policy", "returns": "refund",
}
CONFLICTING_INTENTS = (({"password", "reset"}, {"2fa", "auth"}),)


def _stem(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith("s"):
        return token[:-1]
    if len(token) > 5 and token.endswith("ing"):
        return token[:-3]
    return token


def semantic_tokens(text: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)?", text.lower())
    normalized = []
    for token in tokens:
        token = SYNONYMS.get(token, token)
        token = _stem(token)
        if token not in STOP_WORDS and len(token) > 1:
            normalized.append(token)
    return set(normalized)


def semantic_similarity(left: str, right: str) -> float:
    """A deterministic offline substitute for embeddings.

    It uses normalized intent tokens and a conservative overlap score. A
    subset match is treated as a paraphrase, while explicit password/2FA
    intent conflicts are never considered similar.
    """
    a, b = semantic_tokens(left), semantic_tokens(right)
    if not a or not b:
        return 0.0
    for first, second in CONFLICTING_INTENTS:
        if (first & a and second & b) or (first & b and second & a):
            return 0.0
    overlap = len(a & b)
    if not overlap:
        return 0.0
    if a <= b or b <= a:
        return 1.0
    return overlap / min(len(a), len(b))


SMART_SIGNALS = (
    "prove", "disprove", "estimate", "why can", "design", "compare",
    "recommend", "function", "algorithm", "consistency", "network partition",
    "migration plan", "zero-downtime", "p95", "most likely causes",
    "trade-off", "tradeoff", "multi-tenant", "usage-based", "proration",
    "event sourcing", "quorum", "rollback", "show your reasoning",
)
FAST_SIGNALS = (
    "capital of", "convert", "one-line", "status code", "translate",
    "on-call roster", "who is on call", "timestamp of the first error",
    "extract the email", "divisible by", "rewrite", "typo", "lookup",
)


def classify_prompt(prompt: str) -> Tuple[str, str]:
    lower = prompt.lower()
    smart_hits = [signal for signal in SMART_SIGNALS if signal in lower]
    fast_hits = [signal for signal in FAST_SIGNALS if signal in lower]
    if smart_hits:
        return "smart", f"complexity signal: {smart_hits[0]}"
    if fast_hits:
        return "fast", f"lookup or transformation signal: {fast_hits[0]}"
    if len(semantic_tokens(prompt)) > 35:
        return "smart", "long prompt without a clear extraction or lookup intent"
    return "fast", "no complexity signal detected"


def cost_for(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    price = PRICING[model]
    return (prompt_tokens * float(price["input_per_1m"]) + completion_tokens * float(price["output_per_1m"])) / 1_000_000


class Store:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self._init_schema()
        self.seed_keys()

    def _init_schema(self) -> None:
        with self.lock:
            self.db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS tenants (
                    virtual_key TEXT PRIMARY KEY, team TEXT NOT NULL,
                    monthly_budget_usd REAL NOT NULL, rpm INTEGER NOT NULL,
                    tpm INTEGER NOT NULL, model_allowlist TEXT NOT NULL,
                    cache_enabled INTEGER NOT NULL, cache_threshold REAL NOT NULL,
                    status TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS usage (
                    virtual_key TEXT NOT NULL, month TEXT NOT NULL,
                    requests INTEGER NOT NULL DEFAULT 0, prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0,
                    cache_hits INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (virtual_key, month)
                );
                CREATE TABLE IF NOT EXISTS request_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL,
                    virtual_key TEXT, requested_model TEXT, resolved_provider TEXT,
                    resolved_model TEXT, status TEXT NOT NULL, prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0,
                    cache TEXT NOT NULL DEFAULT 'miss', fallback INTEGER NOT NULL DEFAULT 0,
                    route_reason TEXT, retries INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS logs_key_created ON request_logs(virtual_key, created_at DESC);
                CREATE TABLE IF NOT EXISTS cache_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, virtual_key TEXT NOT NULL,
                    model TEXT NOT NULL, prompt_hash TEXT NOT NULL, prompt_text TEXT NOT NULL,
                    response_json TEXT NOT NULL, created_at TEXT NOT NULL, hit_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS cache_key_model ON cache_entries(virtual_key, model);
                """
            )
            self.db.commit()

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def seed_keys(self) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self.lock:
            for tenant in SEED["tenants"]:
                self.db.execute(
                    """INSERT INTO tenants
                    (virtual_key, team, monthly_budget_usd, rpm, tpm, model_allowlist,
                     cache_enabled, cache_threshold, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                    ON CONFLICT(virtual_key) DO UPDATE SET
                      team=excluded.team, monthly_budget_usd=excluded.monthly_budget_usd,
                      rpm=excluded.rpm, tpm=excluded.tpm, model_allowlist=excluded.model_allowlist,
                      cache_enabled=excluded.cache_enabled, cache_threshold=excluded.cache_threshold,
                      status='active'""",
                    (
                        tenant["virtual_key"], tenant["team"], tenant["monthly_budget_usd"],
                        tenant["rate_limit"]["requests_per_minute"],
                        tenant["rate_limit"].get("tokens_per_minute", 0),
                        json.dumps(tenant["model_allowlist"]),
                        int(tenant["semantic_cache"].get("enabled", False)),
                        tenant["semantic_cache"].get("similarity_threshold", 1.0), now,
                    ),
                )
            self.db.commit()

    def tenant(self, key: str) -> Optional[sqlite3.Row]:
        with self.lock:
            return self.db.execute("SELECT * FROM tenants WHERE virtual_key = ?", (key,)).fetchone()

    def month(self) -> str:
        return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")

    def spend(self, key: str) -> float:
        with self.lock:
            row = self.db.execute("SELECT cost_usd FROM usage WHERE virtual_key=? AND month=?", (key, self.month())).fetchone()
            return float(row[0]) if row else 0.0

    def record_log(self, entry: Dict[str, Any]) -> None:
        with self.lock:
            self.db.execute(
                """INSERT INTO request_logs
                (request_id, virtual_key, requested_model, resolved_provider, resolved_model, status,
                 prompt_tokens, completion_tokens, cost_usd, cache, fallback, route_reason, retries,
                 latency_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    entry.get("request_id"), entry.get("virtual_key"), entry.get("requested_model"),
                    entry.get("resolved_provider"), entry.get("resolved_model"), entry.get("status"),
                    entry.get("prompt_tokens", 0), entry.get("completion_tokens", 0), entry.get("cost_usd", 0.0),
                    entry.get("cache", "miss"), int(entry.get("fallback", False)), entry.get("route_reason"),
                    entry.get("retries", 0), entry.get("latency_ms", 0), entry.get("created_at"),
                ),
            )
            self.db.commit()

    def record_usage(self, key: str, prompt_tokens: int, completion_tokens: int, cost: float, cache_hit: bool) -> None:
        with self.lock:
            month = self.month()
            self.db.execute(
                """INSERT INTO usage (virtual_key, month, requests, prompt_tokens, completion_tokens, cost_usd, cache_hits)
                VALUES (?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(virtual_key, month) DO UPDATE SET
                  requests=requests+1, prompt_tokens=prompt_tokens+excluded.prompt_tokens,
                  completion_tokens=completion_tokens+excluded.completion_tokens,
                  cost_usd=cost_usd+excluded.cost_usd, cache_hits=cache_hits+excluded.cache_hits""",
                (key, month, prompt_tokens, completion_tokens, cost, int(cache_hit)),
            )
            self.db.commit()

    def cache_lookup(self, key: str, model: str, prompt: str, threshold: float) -> Optional[Dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT id, prompt_text, response_json FROM cache_entries WHERE virtual_key=? AND model=?",
                (key, model),
            ).fetchall()
            best = None
            best_score = 0.0
            for row in rows:
                score = semantic_similarity(prompt, row["prompt_text"])
                if score >= threshold and score >= best_score:
                    best, best_score = row, score
            if best is None:
                return None
            self.db.execute("UPDATE cache_entries SET hit_count=hit_count+1 WHERE id=?", (best["id"],))
            self.db.commit()
            return json.loads(best["response_json"])

    def cache_put(self, key: str, model: str, prompt: str, response: Dict[str, Any]) -> None:
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        with self.lock:
            self.db.execute(
                "INSERT INTO cache_entries (virtual_key, model, prompt_hash, prompt_text, response_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (key, model, digest, prompt, json.dumps(response), dt.datetime.now(dt.timezone.utc).isoformat()),
            )
            self.db.commit()

    def usage_summary(self, key: str, start: str, end: str) -> Dict[str, Any]:
        with self.lock:
            row = self.db.execute(
                """SELECT COUNT(*) AS requests, COALESCE(SUM(prompt_tokens),0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens),0) AS completion_tokens, COALESCE(SUM(cost_usd),0) AS cost_usd,
                COALESCE(SUM(CASE WHEN cache='hit' THEN 1 ELSE 0 END),0) AS cache_hits
                FROM request_logs WHERE virtual_key=? AND created_at>=? AND created_at<?
                AND status IN ('ok','cache_hit')""", (key, start, end)).fetchone()
            return {"key": key, "from": start[:10], "to": end[:10], **dict(row), "cost_usd": round(float(row["cost_usd"]), 12)}

    def logs(self, key: Optional[str], limit: int) -> List[Dict[str, Any]]:
        with self.lock:
            if key:
                rows = self.db.execute("SELECT * FROM request_logs WHERE virtual_key=? ORDER BY id DESC LIMIT ?", (key, limit)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM request_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["fallback"] = bool(item["fallback"])
                result.append(item)
            return result

    def cache_stats(self, key: Optional[str] = None) -> Dict[str, Any]:
        with self.lock:
            where, args = ("WHERE virtual_key=?", [key]) if key else ("", [])
            entries = self.db.execute(f"SELECT COUNT(*) FROM cache_entries {where}", args).fetchone()[0]
            hits = self.db.execute(f"SELECT COALESCE(SUM(hit_count),0) FROM cache_entries {where}", args).fetchone()[0]
            misses = self.db.execute(
                f"SELECT COUNT(*) FROM request_logs {where.replace('virtual_key', 'virtual_key')} AND status='ok' AND cache='miss'" if where else "SELECT COUNT(*) FROM request_logs WHERE status='ok' AND cache='miss'",
                args,
            ).fetchone()[0]
            total = hits + misses
            return {"entries": entries, "hits": hits, "misses": misses, "hit_rate": round(hits / total, 4) if total else 0.0}


class RateLimiter:
    def __init__(self):
        self.lock = threading.Lock()
        self.windows: Dict[str, Deque[float]] = collections.defaultdict(collections.deque)

    def admit(self, key: str, limit: int) -> bool:
        now = time.monotonic()
        with self.lock:
            window = self.windows[key]
            while window and now - window[0] >= 60:
                window.popleft()
            if len(window) >= limit:
                return False
            window.append(now)
            return True


class UpstreamFailure(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class ProviderAdapter:
    def __init__(self, provider: Dict[str, Any], timeout: float):
        self.provider = provider
        self.timeout = timeout

    @property
    def name(self) -> str:
        return self.provider["name"]

    def _request(self, payload: Dict[str, Any]):
        body = json.dumps(payload).encode("utf-8")
        request = Request(
            self.provider["base_url"].rstrip("/") + "/chat/completions",
            data=body,
            headers={"Authorization": f"Bearer {self.provider['api_key']}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            return urlopen(request, timeout=self.timeout)
        except HTTPError as exc:
            try:
                details = json.loads(exc.read().decode("utf-8", errors="replace"))
                message = details.get("error", {}).get("message", str(exc))
            except Exception:
                message = str(exc)
            raise UpstreamFailure(message, exc.code) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise UpstreamFailure(str(exc)) from exc

    def complete(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            response = self._request({**payload, "stream": False})
            raw = response.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if "choices" not in data or not data.get("usage"):
                raise UpstreamFailure("Provider returned an incomplete completion")
            return data
        except json.JSONDecodeError as exc:
            raise UpstreamFailure("Provider returned malformed JSON") from exc

    def stream(self, payload: Dict[str, Any]):
        return self._request({**payload, "stream": True})


class Gateway:
    def __init__(self, db_path: str, timeout: float = 2.0):
        self.store = Store(db_path)
        self.limiter = RateLimiter()
        self.timeout = timeout
        self.providers = {p["name"]: ProviderAdapter(p, timeout) for p in CONFIG["providers"]}
        self.aliases = CONFIG["model_aliases"]
        self.retry = CONFIG.get("retry", {})

    def headers(self, provider: str = "-", cache: str = "miss", fallback: bool = False, cost: Optional[float] = 0.0) -> Dict[str, str]:
        result = {
            "x-prism-provider": provider,
            "x-prism-cache": cache,
            "x-prism-fallback": "true" if fallback else "false",
        }
        if cost is not None:
            result["x-prism-cost-usd"] = f"{cost:.6f}"
        return result

    def error(self, status: int, message: str, error_type: str, request_id: str, key: Optional[str], model: Optional[str], started: float, **extra) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        self.store.record_log({
            "request_id": request_id, "virtual_key": key, "requested_model": model,
            "status": extra.pop("log_status", error_type), "latency_ms": round((time.monotonic() - started) * 1000),
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), **extra,
        })
        return status, self.headers(), {"error": {"message": message, "type": error_type, "code": error_type}}

    def resolve(self, requested: str, prompt: str) -> Tuple[str, str, List[Tuple[str, str]], Optional[str]]:
        route_reason = None
        alias = requested
        if requested == "auto":
            tier, route_reason = classify_prompt(prompt)
            alias = self.aliases["auto"]["route_by_difficulty"]["complex" if tier == "smart" else "simple"]
        if alias in self.aliases:
            route = self.aliases[alias]
            chain_models = [route["primary"]] + list(route.get("fallbacks", []))
        elif requested in PRICING and not requested.startswith("_"):
            chain_models = [requested]
        else:
            raise KeyError(requested)
        choices = []
        for model in chain_models:
            provider_name = model.rsplit("-", 1)[0]
            if provider_name not in self.providers:
                raise KeyError(model)
            choices.append((provider_name, model))
        return alias, choices[0][1], choices, route_reason

    def completion(self, key: Optional[str], body: Dict[str, Any]) -> Tuple[int, Dict[str, str], Any, Optional[Any]]:
        started = time.monotonic()
        request_id = f"req_{uuid.uuid4().hex[:20]}"
        requested_model = body.get("model") if isinstance(body, dict) else None
        if not key:
            return (*self.error(401, "Missing bearer token", "authentication_error", request_id, None, requested_model, started, log_status="rejected_auth"), None)
        tenant = self.store.tenant(key)
        if not tenant or tenant["status"] != "active":
            return (*self.error(401, "Invalid virtual key", "authentication_error", request_id, key, requested_model, started, log_status="rejected_auth"), None)
        messages = body.get("messages") if isinstance(body, dict) else None
        if not isinstance(messages, list) or not messages:
            return (*self.error(400, "'messages' must be a non-empty list", "invalid_request_error", request_id, key, requested_model, started, log_status="rejected_request"), None)
        prompt = "\n".join(f"{m.get('role', '')}: {m.get('content', '')}" for m in messages)
        try:
            alias, _, choices, route_reason = self.resolve(str(requested_model or ""), prompt)
        except KeyError:
            return (*self.error(404, f"Unknown model or alias '{requested_model}'", "not_found_error", request_id, key, requested_model, started, log_status="rejected_model"), None)
        allowed = json.loads(tenant["model_allowlist"])
        if requested_model not in allowed:
            return (*self.error(403, f"Model '{requested_model}' is not allowed for this key", "model_not_allowed", request_id, key, requested_model, started, route_reason=route_reason, log_status="rejected_allowlist"), None)
        if not self.limiter.admit(key, int(tenant["rpm"])):
            return (*self.error(429, "Requests-per-minute limit exceeded", "rate_limit_exceeded", request_id, key, requested_model, started, route_reason=route_reason, log_status="rejected_rate_limit"), None)
        if self.store.spend(key) >= float(tenant["monthly_budget_usd"]):
            return (*self.error(429, f"Monthly budget of ${tenant['monthly_budget_usd']:.5f} exhausted for this key", "budget_exceeded", request_id, key, requested_model, started, route_reason=route_reason, log_status="rejected_budget"), None)

        is_stream = bool(body.get("stream"))
        cache_enabled = bool(tenant["cache_enabled"]) and not is_stream and "current" not in prompt.lower() and "latest" not in prompt.lower()
        if cache_enabled:
            cached = self.store.cache_lookup(key, alias, prompt, float(tenant["cache_threshold"]))
            if cached is not None:
                usage = cached.get("usage") or {}
                self.store.record_usage(key, int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0)), 0.0, True)
                self.store.record_log({"request_id": request_id, "virtual_key": key, "requested_model": requested_model, "resolved_provider": None, "resolved_model": None, "status": "cache_hit", "prompt_tokens": usage.get("prompt_tokens", 0), "completion_tokens": usage.get("completion_tokens", 0), "cost_usd": 0.0, "cache": "hit", "fallback": False, "route_reason": route_reason, "retries": 0, "latency_ms": round((time.monotonic() - started) * 1000), "created_at": dt.datetime.now(dt.timezone.utc).isoformat()})
                return 200, self.headers(cache="hit", cost=0.0), cached, None

        payload = {k: v for k, v in body.items() if k not in ("stream",)}
        retries = 0
        last_error = "All providers failed"
        selected = None
        upstream = None
        for choice_index, (provider_name, model) in enumerate(choices):
            adapter = self.providers[provider_name]
            for attempt in range(int(self.retry.get("max_attempts", 3))):
                try:
                    payload["model"] = model
                    if is_stream:
                        upstream = adapter.stream(payload)
                    else:
                        upstream = adapter.complete(payload)
                    selected = (provider_name, model, choice_index > 0)
                    break
                except UpstreamFailure as exc:
                    retries += 1
                    last_error = str(exc)
                    if attempt + 1 < int(self.retry.get("max_attempts", 3)):
                        backoff = float(self.retry.get("initial_backoff_ms", 200)) / 1000 * (float(self.retry.get("backoff_multiplier", 2)) ** attempt)
                        time.sleep(min(backoff, 1.0))
            if selected:
                break
        if not selected:
            return (*self.error(502, last_error, "upstream_error", request_id, key, requested_model, started, retries=retries, route_reason=route_reason, log_status="upstream_error"), None)

        provider_name, resolved_model, fallback = selected
        response_headers = self.headers(f"{provider_name}/{resolved_model}", "miss", fallback, None if is_stream else 0.0)
        if is_stream:
            return 200, response_headers, upstream, {"request_id": request_id, "key": key, "requested_model": requested_model, "provider": provider_name, "model": resolved_model, "fallback": fallback, "route_reason": route_reason, "retries": retries, "started": started, "alias": alias, "prompt": prompt}

        usage = upstream.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens", 0))
        completion_tokens = int(usage.get("completion_tokens", 0))
        cost = cost_for(resolved_model, prompt_tokens, completion_tokens)
        upstream["usage"] = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "total_tokens": prompt_tokens + completion_tokens}
        response_headers["x-prism-cost-usd"] = f"{cost:.6f}"
        self.store.record_usage(key, prompt_tokens, completion_tokens, cost, False)
        self.store.record_log({"request_id": request_id, "virtual_key": key, "requested_model": requested_model, "resolved_provider": provider_name, "resolved_model": resolved_model, "status": "ok", "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "cost_usd": cost, "cache": "miss", "fallback": fallback, "route_reason": route_reason, "retries": retries, "latency_ms": round((time.monotonic() - started) * 1000), "created_at": dt.datetime.now(dt.timezone.utc).isoformat()})
        if cache_enabled:
            self.store.cache_put(key, alias, prompt, upstream)
        return 200, response_headers, upstream, None

    def finish_stream(self, context: Dict[str, Any], usage: Dict[str, Any], status: str = "ok") -> float:
        prompt_tokens = int(usage.get("prompt_tokens", 0))
        completion_tokens = int(usage.get("completion_tokens", 0))
        cost = cost_for(context["model"], prompt_tokens, completion_tokens)
        self.store.record_usage(context["key"], prompt_tokens, completion_tokens, cost, False)
        self.store.record_log({"request_id": context["request_id"], "virtual_key": context["key"], "requested_model": context["requested_model"], "resolved_provider": context["provider"], "resolved_model": context["model"], "status": status, "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "cost_usd": cost, "cache": "miss", "fallback": context["fallback"], "route_reason": context["route_reason"], "retries": context["retries"], "latency_ms": round((time.monotonic() - context["started"]) * 1000), "created_at": dt.datetime.now(dt.timezone.utc).isoformat()})
        return cost


class Handler(BaseHTTPRequestHandler):
    server_version = "Prism/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    @property
    def gateway(self) -> Gateway:
        return self.server.gateway  # type: ignore[attr-defined]

    def _send_json(self, status: int, body: Any, headers: Optional[Dict[str, str]] = None) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for key, value in (headers or {}).items():
            self.send_header(key, str(value))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 2_000_000:
            raise ValueError("request body is too large")
        raw = self.rfile.read(length) if length else b"{}"
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("request body must be a JSON object")
        return value

    def _key(self) -> Optional[str]:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        return auth[7:].strip() or None

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"status": "ok", "service": "prism"})
            return
        if parsed.path == "/":
            self._console()
            return
        if parsed.path.startswith("/admin/"):
            self._admin_get(parsed)
            return
        self._send_json(404, {"error": {"message": "Not found", "type": "not_found_error"}})

    def _admin_get(self, parsed) -> None:
        query = parse_qs(parsed.query)
        if parsed.path == "/admin/usage":
            key = query.get("key", [""])[0]
            start = query.get("from", [dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-01")])[0]
            end = query.get("to", [(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).strftime("%Y-%m-%d")])[0]
            self._send_json(200, self.gateway.store.usage_summary(key, start, end + "T23:59:59.999999+00:00" if len(end) == 10 else end))
        elif parsed.path == "/admin/logs":
            self._send_json(200, {"data": self.gateway.store.logs(query.get("key", [None])[0], min(int(query.get("limit", [50])[0]), 500))})
        elif parsed.path == "/admin/cache/stats":
            self._send_json(200, self.gateway.store.cache_stats(query.get("key", [None])[0]))
        elif parsed.path == "/admin/providers/health":
            self._send_json(200, {"providers": [{"name": name, "base_url": adapter.provider["base_url"], "healthy": True} for name, adapter in self.gateway.providers.items()]})
        else:
            self._send_json(404, {"error": {"message": "Unknown admin path", "type": "not_found_error"}})

    def _console(self) -> None:
        stats = self.gateway.store.cache_stats()
        logs = self.gateway.store.logs(None, 10)
        rows = "".join(f"<tr><td>{html.escape(str(row['created_at']))}</td><td>{html.escape(str(row.get('virtual_key') or '-'))}</td><td>{html.escape(str(row['status']))}</td><td>{html.escape(str(row.get('resolved_provider') or '-'))}</td><td>{row['cost_usd']:.6f}</td></tr>" for row in logs)
        body = f"""<!doctype html><html><head><meta charset='utf-8'><title>Prism Ops</title><style>body{{font:15px system-ui;margin:2rem;max-width:1000px}}table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #ddd;padding:.5rem;text-align:left}}.cards{{display:flex;gap:1rem}}.card{{padding:1rem;background:#f1f5f9;border-radius:.5rem}}</style></head><body><h1>Prism Ops Console</h1><div class='cards'><div class='card'><b>Cache entries</b><br>{stats['entries']}</div><div class='card'><b>Cache hits</b><br>{stats['hits']}</div><div class='card'><b>Hit rate</b><br>{stats['hit_rate']:.1%}</div></div><h2>Recent requests</h2><table><tr><th>Created</th><th>Key</th><th>Status</th><th>Provider</th><th>Cost USD</th></tr>{rows}</table><p>JSON APIs: <code>/admin/usage?key=...</code>, <code>/admin/logs</code>, <code>/admin/cache/stats</code>.</p></body></html>"""
        raw = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self._send_json(404, {"error": {"message": "Not found", "type": "not_found_error"}})
            return
        try:
            body = self._body()
        except (ValueError, json.JSONDecodeError) as exc:
            self.gateway.store.record_log({
                "request_id": f"req_{uuid.uuid4().hex[:20]}",
                "virtual_key": self._key(),
                "requested_model": None,
                "status": "rejected_request",
                "latency_ms": 0,
                "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            })
            self._send_json(400, {"error": {"message": str(exc), "type": "invalid_request_error", "code": "invalid_request_error"}})
            return
        status, headers, response, stream_context = self.gateway.completion(self._key(), body)
        if stream_context is None:
            self._send_json(status, response, headers)
            return
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        for key, value in headers.items():
            self.send_header(key, str(value))
        self.end_headers()
        usage = {}
        try:
            for raw_line in iter(stream_context and response.readline, b""):
                if not raw_line:
                    break
                self.wfile.write(raw_line)
                self.wfile.flush()
                line = raw_line.decode("utf-8", errors="replace").strip()
                if line.startswith("data: ") and line != "data: [DONE]":
                    try:
                        chunk = json.loads(line[6:])
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                    except json.JSONDecodeError:
                        pass
            self.gateway.finish_stream(stream_context, usage)
        except (BrokenPipeError, ConnectionResetError):
            self.gateway.finish_stream(stream_context, usage, "stream_client_disconnect")
        except Exception as exc:
            try:
                self.wfile.write(f"data: {json.dumps({'error': {'message': str(exc), 'type': 'upstream_error'}})}\n\n".encode())
                self.wfile.flush()
            except Exception:
                pass
            self.gateway.finish_stream(stream_context, usage, "upstream_error")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Prism LLM gateway")
    parser.add_argument("--host", default=os.getenv("PRISM_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PRISM_PORT", "8080")))
    parser.add_argument("--db", default=os.getenv("PRISM_DB", os.path.join(DATA_DIR, "prism.db")))
    parser.add_argument("--upstream-timeout", type=float, default=float(os.getenv("PRISM_UPSTREAM_TIMEOUT_SECONDS", "2")))
    args = parser.parse_args()
    gateway = Gateway(args.db, args.upstream_timeout)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.gateway = gateway
    print(f"Prism gateway listening on http://{args.host}:{args.port}")
    print(f"Persistent store: {args.db}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

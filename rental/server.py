#!/usr/bin/env python3
"""
CYBER CIV — licensed rental backend.

A metered API proxy: customers get their own API keys, every chat request is
authenticated, injected with the CIV-GUIDE system prompt + knowledge base,
forwarded to the upstream LLM provider (key held server-side only), and
metered against the customer's monthly tier limit.

Stdlib only. No dependencies.

Endpoints
---------
GET  /healthz                  -> {"ok": true}
POST /v1/chat/completions      -> customer auth; OpenAI-compatible proxy
GET  /v1/usage                  -> customer auth; own usage vs tier limit
POST /admin/customers           -> admin auth; {"name","tier","monthly_limit"?}
GET  /admin/customers           -> admin auth; list customers (no raw keys)
POST /admin/customers/<id>/revoke -> admin auth
GET  /admin/usage               -> admin auth; totals per customer

Environment
-----------
RENTAL_ADMIN_TOKEN       admin bearer token (required)
RENTAL_PROVIDER_KEY      upstream LLM API key (required, never leaves server)
RENTAL_PROVIDER_BASE_URL upstream base URL (default https://api.openai.com/v1)
RENTAL_MODEL             default model (default gpt-4o-mini)
RENTAL_MODELS            comma-separated model allowlist (default: just
                         RENTAL_MODEL — caller-chosen models outside this
                         list are rejected with 400)
RENTAL_MAX_TOKENS        max_tokens cap for caller requests (default 4096;
                         larger values are clamped, not rejected)
RENTAL_ADMIN_RATE_LIMIT  admin-endpoint requests/minute per IP (default 30)
RENTAL_BIND_ALL          set to "1" to bind 0.0.0.0 (Render deploy);
                         default binds 127.0.0.1
RENTAL_PROMPT_DIR        dir with SYSTEM_PROMPT.md + KNOWLEDGE.md
                         (default ../assistant relative to this file)
RENTAL_DB                sqlite path (default rental.db next to this file)
RENTAL_PORT              listen port (default 8765)
RENTAL_RATE_LIMIT        requests/minute per key (default 30)

Copyright (c) 2026 Paris Pehlivanovic. All rights reserved.
PROPRIETARY — see LICENSE for terms.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Shared SSRF guard (repo root). Rental runs as a script / imported
# with only its own dir on sys.path, so add the repo root first.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from safe_fetch import validate_url  # noqa: E402

HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def env(name, default=None, required=False):
    v = os.environ.get(name, default)
    if required and not v:
        raise SystemExit(f"{name} is required")
    return v


ADMIN_TOKEN = env("RENTAL_ADMIN_TOKEN", required=True)
PROVIDER_KEY = env("RENTAL_PROVIDER_KEY", required=True)
PROVIDER_BASE = env("RENTAL_PROVIDER_BASE_URL", "https://api.openai.com/v1").rstrip("/")
MODEL = env("RENTAL_MODEL", "gpt-4o-mini")
# Model allowlist (F-S7): only operator-configured models are ever
# forwarded to the paid upstream. RENTAL_MODELS is a comma-separated
# list; when unset, the allowlist is exactly the default model.
ALLOWED_MODELS = frozenset(
    m.strip() for m in
    env("RENTAL_MODELS", MODEL).split(",") if m.strip())
# Cap on caller-supplied max_tokens (F-S7). Larger values are clamped
# to this, so a caller cannot make the operator pay for an unbounded
# completion in one request.
MAX_TOKENS = int(env("RENTAL_MAX_TOKENS", "4096"))
# Caps on caller-supplied messages (F-S7): at most 100 messages, each
# content at most 8000 chars. Above that the request is rejected 400.
MAX_MESSAGES = 100
MAX_MESSAGE_CHARS = 8000
# Maximum request body size (F-S6). Chat/admin bodies are small JSON;
# 1 MiB is generous. Above that the request is rejected 413 before
# any of the body is read.
MAX_BODY_BYTES = 1_048_576
PROMPT_DIR = Path(env("RENTAL_PROMPT_DIR", str(HERE.parent / "assistant")))
DB_PATH = Path(env("RENTAL_DB", str(HERE / "rental.db")))
PORT = int(env("RENTAL_PORT", "8765"))
RATE_LIMIT = int(env("RENTAL_RATE_LIMIT", "30"))
# Admin-endpoint rate limit, requests/minute per client IP (F-S19).
ADMIN_RATE_LIMIT = int(env("RENTAL_ADMIN_RATE_LIMIT", "30"))

TIERS = {
    "starter": 1_000,
    "pro": 10_000,
    "enterprise": 0,  # 0 = unlimited
}

SYSTEM_PROMPT = (PROMPT_DIR / "SYSTEM_PROMPT.md").read_text()
KNOWLEDGE = (PROMPT_DIR / "KNOWLEDGE.md").read_text()
GUIDE_SYSTEM = (SYSTEM_PROMPT + "\n\nKNOWLEDGE BASE:\n" + KNOWLEDGE)[:12000]

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

_db_lock = threading.Lock()

def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _db_lock, db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS customers (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE,
                key_prefix TEXT NOT NULL,
                tier TEXT NOT NULL DEFAULT 'starter',
                monthly_limit INTEGER NOT NULL DEFAULT 1000,
                revoked INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS usage (
                id INTEGER PRIMARY KEY,
                customer_id INTEGER NOT NULL REFERENCES customers(id),
                ts TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_usage_customer_ts
                ON usage(customer_id, ts);
        """)


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def month_start() -> str:
    return datetime.now(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def create_customer(name: str, tier: str = "starter",
                    monthly_limit: int | None = None) -> dict:
    tier = tier.lower()
    if tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r}; choose from {sorted(TIERS)}")
    limit = TIERS[tier] if monthly_limit is None else int(monthly_limit)
    raw = "civ_" + secrets.token_urlsafe(32)
    with _db_lock, db() as conn:
        cur = conn.execute(
            "INSERT INTO customers (name, key_hash, key_prefix, tier,"
            " monthly_limit, created_at) VALUES (?,?,?,?,?,?)",
            (name, hash_key(raw), raw[:10] + "…", tier, limit,
             datetime.now(timezone.utc).isoformat()))
        cid = cur.lastrowid
    return {"id": cid, "name": name, "tier": tier,
            "monthly_limit": limit, "api_key": raw}


def find_customer(raw: str) -> sqlite3.Row | None:
    with _db_lock, db() as conn:
        row = conn.execute(
            "SELECT * FROM customers WHERE key_hash = ? AND revoked = 0",
            (hash_key(raw),)).fetchone()
    return row


def log_usage(customer_id: int, model: str, usage: dict):
    with _db_lock, db() as conn:
        conn.execute(
            "INSERT INTO usage (customer_id, ts, model, prompt_tokens,"
            " completion_tokens, total_tokens) VALUES (?,?,?,?,?,?)",
            (customer_id, datetime.now(timezone.utc).isoformat(), model,
             int(usage.get("prompt_tokens", 0)),
             int(usage.get("completion_tokens", 0)),
             int(usage.get("total_tokens", 0))))


def usage_summary(customer_id: int) -> dict:
    with _db_lock, db() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS messages,
                      COALESCE(SUM(total_tokens),0) AS tokens
               FROM usage WHERE customer_id = ? AND ts >= ?""",
            (customer_id, month_start())).fetchone()
    return {"messages": row["messages"], "tokens": row["tokens"]}


# ---------------------------------------------------------------------------
# Rate limiting (in-memory, per key hash / per IP)
# ---------------------------------------------------------------------------

_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def _window_ok(store: dict[str, list[float]], key: str, limit: int) -> bool:
    now = time.time()
    with _hits_lock:
        lst = store.setdefault(key, [])
        lst[:] = [t for t in lst if now - t < 60]
        if len(lst) >= limit:
            return False
        lst.append(now)
        return True


def rate_ok(key_hash: str) -> bool:
    return _window_ok(_hits, key_hash, RATE_LIMIT)


# Admin endpoints get their own bucket, keyed by client IP (F-S19).
# The chat limiter above is per customer key; admin has one shared
# token, so per-IP is the only key that separates callers.
_admin_hits: dict[str, list[float]] = {}


def admin_rate_ok(ip: str) -> bool:
    return _window_ok(_admin_hits, ip, ADMIN_RATE_LIMIT)


# ---------------------------------------------------------------------------
# Security headers (F-S14)
# ---------------------------------------------------------------------------
# Conservative set on every JSON response. No HSTS: this service is
# reached over plain HTTP on localhost / behind the operator's own
# TLS-terminating proxy, and HSTS over HTTP is ignored by browsers.
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Cache-Control": "no-store",
}


def _apply_security_headers(handler: BaseHTTPRequestHandler) -> None:
    for name, value in SECURITY_HEADERS.items():
        handler.send_header(name, value)


# ---------------------------------------------------------------------------
# Upstream provider
# ---------------------------------------------------------------------------

class ProviderError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def provider_chat(messages: list, model: str, **kwargs) -> dict:
    payload = {"model": model, "messages": messages}
    payload.update(kwargs)
    url = f"{PROVIDER_BASE}/chat/completions"
    # SSRF guard (F-S11): the provider base is operator-configured
    # (env), so plain http to loopback is allowed for local stubs;
    # anything else must be https to a public address.
    try:
        validate_url(url, allow_loopback=True)
    except ValueError as e:
        raise ProviderError(502, f"upstream URL blocked: {e}")
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {PROVIDER_KEY}",
                 "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:  # nosec B310 - URL validated by safe_fetch.validate_url above
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode()).get("error", {}).get(
                "message", "")
        except Exception:
            detail = ""
        raise ProviderError(e.code, detail or f"upstream HTTP {e.code}")
    except urllib.error.URLError as e:
        raise ProviderError(502, f"upstream unreachable: {e.reason}")


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "CIVRental/1.0"

    # -- helpers ---------------------------------------------------------
    def _send(self, status: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        _apply_security_headers(self)
        self.end_headers()
        self.wfile.write(body)

    class BodyTooLargeError(ValueError):
        """Request body exceeds MAX_BODY_BYTES. Mapped to HTTP 413."""

    def _body(self) -> dict:
        # F-S6: a malformed Content-Length used to raise an uncaught
        # ValueError (500); an absent cap let a caller make the server
        # read an unbounded body. Both are rejected here, before any
        # of the body is read.
        raw_length = self.headers.get("Content-Length", 0) or 0
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            raise ValueError("malformed Content-Length")
        if length < 0:
            raise ValueError("malformed Content-Length")
        if not length:
            return {}
        if length > MAX_BODY_BYTES:
            raise self.BodyTooLargeError(
                f"request body too large: {length} bytes "
                f"(max {MAX_BODY_BYTES})"
            )
        try:
            return json.loads(self.rfile.read(length).decode())
        except (ValueError, UnicodeDecodeError):
            raise ValueError("request body is not valid JSON")

    def _read_body(self):
        """Read the request body, sending 400/413 on error.

        Returns the parsed dict, or None when an error was sent.
        """
        try:
            return self._body()
        except self.BodyTooLargeError as e:
            self._send(413, {"error": str(e)})
            return None
        except ValueError as e:
            self._send(400, {"error": str(e)})
            return None

    def _bearer(self) -> str:
        auth = self.headers.get("Authorization", "")
        m = re.match(r"(?i)^Bearer\s+(\S+)$", auth.strip())
        return m.group(1) if m else ""

    def _require_admin(self) -> bool:
        # F-S19: admin endpoints are rate-limited per client IP, so a
        # leaked-or-guessed token cannot be brute-forced without bound
        # and a bad actor cannot hammer the admin surface for free.
        # The limit is checked before the token so the 401 path itself
        # is also bounded; a failed check returns 429.
        if not admin_rate_ok(self.client_address[0]):
            self._send(429, {"error": "rate limit exceeded, slow down"})
            return False
        if not hmac.compare_digest(self._bearer(), ADMIN_TOKEN):
            self._send(401, {"error": "admin authentication required"})
            return False
        return True

    def _require_customer(self) -> sqlite3.Row | None:
        raw = self._bearer()
        if not raw:
            self._send(401, {"error": "customer API key required"})
            return None
        cust = find_customer(raw)
        if cust is None:
            self._send(401, {"error": "invalid or revoked API key"})
            return None
        if not rate_ok(cust["key_hash"]):
            self._send(429, {"error": "rate limit exceeded, slow down"})
            return None
        return cust

    def log_message(self, fmt, *args):  # quieter logs
        pass

    # -- routing ---------------------------------------------------------
    def do_GET(self):
        if self.path == "/healthz":
            return self._send(200, {"ok": True})
        if self.path == "/v1/usage":
            cust = self._require_customer()
            if cust is None:
                return
            used = usage_summary(cust["id"])
            limit = cust["monthly_limit"]
            return self._send(200, {
                "tier": cust["tier"],
                "messages_used": used["messages"],
                "messages_limit": limit if limit else "unlimited",
                "tokens_total": used["tokens"],
            })
        if self.path == "/admin/customers":
            if not self._require_admin():
                return
            with _db_lock, db() as conn:
                rows = conn.execute(
                    "SELECT id,name,key_prefix,tier,monthly_limit,revoked,"
                    "created_at FROM customers ORDER BY id").fetchall()
            return self._send(200, {"customers": [dict(r) for r in rows]})
        if self.path == "/admin/usage":
            if not self._require_admin():
                return
            with _db_lock, db() as conn:
                rows = conn.execute(
                    """SELECT c.id, c.name, c.tier, COUNT(u.id) AS messages,
                              COALESCE(SUM(u.total_tokens),0) AS tokens
                       FROM customers c LEFT JOIN usage u
                         ON u.customer_id = c.id AND u.ts >= ?
                       GROUP BY c.id ORDER BY c.id""",
                    (month_start(),)).fetchall()
            return self._send(200, {"usage": [dict(r) for r in rows]})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/v1/chat/completions":
            return self._chat()
        if self.path == "/admin/customers":
            if not self._require_admin():
                return
            data = self._read_body()
            if data is None:
                return
            try:
                cust = create_customer(
                    data.get("name", "unnamed"),
                    data.get("tier", "starter"),
                    data.get("monthly_limit"))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            # api_key is shown ONCE — it is stored only as a hash.
            return self._send(201, cust)
        m = re.fullmatch(r"/admin/customers/(\d+)/revoke", self.path)
        if m:
            if not self._require_admin():
                return
            with _db_lock, db() as conn:
                cur = conn.execute(
                    "UPDATE customers SET revoked = 1 WHERE id = ?",
                    (int(m.group(1)),))
            if cur.rowcount:
                return self._send(200, {"revoked": int(m.group(1))})
            return self._send(404, {"error": "customer not found"})
        return self._send(404, {"error": "not found"})

    # -- chat proxy ------------------------------------------------------
    def _chat(self):
        cust = self._require_customer()
        if cust is None:
            return
        limit = cust["monthly_limit"]
        if limit and usage_summary(cust["id"])["messages"] >= limit:
            return self._send(402, {
                "error": "monthly message limit reached",
                "tier": cust["tier"],
                "contact": "Pehlivanovicparis@gmail.com",
            })
        data = self._read_body()
        if data is None:
            return
        messages = data.get("messages")
        if not isinstance(messages, list) or not messages:
            return self._send(400, {"error": "messages[] is required"})
        if len(messages) > MAX_MESSAGES:
            return self._send(400, {
                "error": f"at most {MAX_MESSAGES} messages per request"})
        for m in messages:
            if not isinstance(m, dict):
                return self._send(400, {
                    "error": "each message must be an object"})
            content = m.get("content", "")
            if isinstance(content, str) and len(content) > MAX_MESSAGE_CHARS:
                return self._send(400, {
                    "error": f"message content over {MAX_MESSAGE_CHARS} chars"})
        # F-S7: only operator-configured models reach the paid
        # upstream. A caller-chosen model outside the allowlist is
        # rejected; the default applies when none is given.
        model = data.get("model", MODEL)
        if model not in ALLOWED_MODELS:
            return self._send(400, {
                "error": f"model {model!r} is not available"})
        # Inject the CIV-GUIDE identity ahead of the customer's messages.
        upstream_messages = ([{"role": "system", "content": GUIDE_SYSTEM}]
                             + messages)
        passthrough = {k: v for k, v in data.items()
                       if k in ("temperature", "top_p",
                                "frequency_penalty", "presence_penalty")}
        if "max_tokens" in data:
            # F-S7: clamp, never forward unbounded.
            try:
                passthrough["max_tokens"] = max(
                    1, min(int(data["max_tokens"]), MAX_TOKENS))
            except (TypeError, ValueError):
                return self._send(400, {
                    "error": "max_tokens must be an integer"})
        try:
            result = provider_chat(upstream_messages, model, **passthrough)
        except ProviderError as e:
            return self._send(502, {"error": f"provider error: {e}"})
        log_usage(cust["id"], model, result.get("usage", {}))
        return self._send(200, result)


def main():
    init_db()
    # Bind 127.0.0.1 by default (F-S12). Bind 0.0.0.0 only when the
    # operator explicitly opts in with RENTAL_BIND_ALL=1 — the Render
    # deploy needs it because Render routes traffic straight to the
    # process with no reverse proxy in front; anywhere else the
    # loopback bind keeps the service off the network.
    host = "0.0.0.0" if env("RENTAL_BIND_ALL", "") == "1" else "127.0.0.1"  # nosec B104 - 0.0.0.0 only on explicit RENTAL_BIND_ALL=1 opt-in
    server = ThreadingHTTPServer((host, PORT), Handler)
    print(f"CIV rental backend on {host}:{PORT} "
          f"(model={MODEL}, db={DB_PATH})")
    print("Put it behind a reverse proxy (nginx/Caddy) with TLS for production.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

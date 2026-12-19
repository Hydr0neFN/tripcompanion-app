# -*- coding: utf-8 -*-
"""OAuth 2.1 authorization server for TripCompanion's /mcp endpoint.

Adapted for claude.ai custom connectors:
  - RFC 9728 protected resource metadata
  - RFC 8414 authorization server metadata
  - RFC 7591 dynamic client registration (redirect allowlist, rate limit, eviction)
  - Authorization code + PKCE S256 (consent via owner-minted single-use setup code)
  - Hashed token store in data/mcpoauth.json (tca_ access 1h, tcr_ refresh 90d sliding)
  - Refresh tokens are NOT rotated to avoid stranding connectors on dropped responses.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

ACCESS_PREFIX = "tca_"
REFRESH_PREFIX = "tcr_"
ACCESS_SECONDS = 3600
REFRESH_DAYS = 90
CODE_SECONDS = 600
SETUP_CODE_SECONDS = 900
SETUP_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
SETUP_CODE_LEN = 8
MAX_SETUP_CODES = 5
SCOPE = "trip"
MAX_CLIENTS = 200
MAX_GRANTS = 50
UNUSED_CLIENT_SECONDS = 86400
LAST_USED_DEBOUNCE_S = 60

ALLOWED_REDIRECTS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
CLIENT_NAME_RE = re.compile(r"[^\w .()/-]", re.ASCII)


class OAuthError(Exception):
    """RFC 6749 error with HTTP status."""

    def __init__(self, code: str, description: str = "", status: int = 400) -> None:
        super().__init__(description or code)
        self.code = code
        self.description = description
        self.status = status

    def body(self) -> dict:
        out = {"error": self.code}
        if self.description:
            out["error_description"] = self.description
        return out


class SlidingThrottle:
    """In-memory per-IP sliding-window rate limiter with pruning."""

    def __init__(self, limit: int, window_seconds: int, global_limit: int = 0) -> None:
        self.limit = limit
        self.window = window_seconds
        self.global_limit = global_limit
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}
        self._global: list[float] = []

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        self._global = [t for t in self._global if t > cutoff]
        stale = [k for k, v in self._hits.items() if not any(t > cutoff for t in v)]
        for k in stale:
            self._hits.pop(k, None)
        for k, v in list(self._hits.items()):
            self._hits[k] = [t for t in v if t > cutoff]

    def allow(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            self._prune(now)
            if self.global_limit and len(self._global) >= self.global_limit:
                return False
            return len(self._hits.get(key, ())) < self.limit

    def record(self, key: str) -> None:
        now = time.time()
        with self._lock:
            self._prune(now)
            self._hits.setdefault(key, []).append(now)
            self._global.append(now)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()
            self._global.clear()


def now_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts is not None else datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def redirect_allowed(uri: str) -> bool:
    if not isinstance(uri, str) or len(uri) > 500:
        return False
    if uri in ALLOWED_REDIRECTS:
        return True
    try:
        parts = urllib.parse.urlsplit(uri)
    except ValueError:
        return False
    if parts.scheme != "http" or parts.fragment or parts.username or parts.password:
        return False
    try:
        parts.port
    except ValueError:
        return False
    return parts.hostname in LOOPBACK_HOSTS


def redirect_matches(registered: list, presented: str) -> bool:
    """Exact match, except loopback redirects may differ in port only (RFC 8252 s7.3)."""
    if presented in registered:
        return True
    if not redirect_allowed(presented) or "\\" in presented:
        return False
    try:
        p = urllib.parse.urlsplit(presented)
    except ValueError:
        return False
    if p.scheme != "http" or p.hostname not in LOOPBACK_HOSTS:
        return False
    for r in registered:
        try:
            q = urllib.parse.urlsplit(r)
        except ValueError:
            continue
        if (q.scheme, q.hostname, q.path, q.query) == (p.scheme, p.hostname, p.path, p.query):
            return True
    return False


def pkce_ok(verifier: str, challenge: str) -> bool:
    if not verifier or not (43 <= len(verifier) <= 128):
        return False
    digest = hashlib.sha256(verifier.encode("ascii", "replace")).digest()
    want = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(want, challenge or "")


def clean_name(name) -> str:
    name = CLIENT_NAME_RE.sub("", str(name or "")).strip()
    return name[:60] or "unnamed client"


def _empty_data() -> dict:
    return {"clients": {}, "grants": [], "setup_codes": []}


class Store:
    """Registered clients, hashed setup codes, and hashed grants on disk; auth codes in memory."""

    def __init__(self, path_fn: Callable[[], Path]) -> None:
        self._path_fn = path_fn
        self._lock = threading.RLock()
        self._raw = None
        self._cached_path: Path | None = None
        self._data = _empty_data()
        self._codes: dict[str, dict] = {}

    @property
    def path(self) -> Path:
        return self._path_fn()

    def reset_memory(self) -> None:
        """Clear in-memory auth codes and cached file state (used by tests)."""
        with self._lock:
            self._codes.clear()
            self._raw = None
            self._cached_path = None
            self._data = _empty_data()

    def _load(self) -> dict:
        p = self.path
        try:
            raw = p.read_bytes()
        except OSError:
            self._raw, self._cached_path, self._data = None, p, _empty_data()
            return self._data
        if p != self._cached_path or raw != self._raw:
            try:
                data = json.loads(raw.decode("utf-8"))
                if not (isinstance(data, dict) and isinstance(data.get("clients"), dict)
                        and isinstance(data.get("grants"), list)):
                    raise ValueError("shape")
                data["grants"] = [g for g in data["grants"] if isinstance(g, dict)]
                sc = data.get("setup_codes")
                data["setup_codes"] = [s for s in sc if isinstance(s, dict)] if isinstance(sc, list) else []
                self._data, self._raw, self._cached_path = data, raw, p
            except Exception:
                self._data, self._raw, self._cached_path = _empty_data(), None, p
        return self._data

    def _save(self, data: dict) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, str(p))
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:
            os.chmod(str(p), 0o600)
        except OSError:
            pass
        self._raw = None

    # -- setup codes (owner-minted, single-use, hashed) ----------------------

    def issue_setup_code(self, person: str) -> dict:
        person = str(person or "").strip()
        if not (1 <= len(person) <= 20):
            raise OAuthError("invalid_request", "person 需為 1 到 20 個字", 400)
        now = time.time()
        with self._lock:
            data = self._load()
            live = [s for s in data["setup_codes"] if float(s.get("exp", 0)) > now]
            if len(live) >= MAX_SETUP_CODES:
                data["setup_codes"] = live
                self._save(data)
                raise OAuthError("too_many_codes", "同時最多 5 組有效連線碼，請稍後再試", 429)
            code = "".join(secrets.choice(SETUP_CODE_ALPHABET) for _ in range(SETUP_CODE_LEN))
            exp = now + SETUP_CODE_SECONDS
            live.append({
                "hash": hash_secret(code),
                "person": person,
                "created_at": now_iso(now),
                "exp": exp,
            })
            data["setup_codes"] = live
            self._save(data)
        return {"code": code, "expires_at": now_iso(exp), "person": person}

    def consume_setup_code(self, presented: str) -> str | None:
        normalized = "".join(str(presented or "").upper().split())
        if not normalized or len(normalized) != SETUP_CODE_LEN:
            return None
        want = hash_secret(normalized)
        now = time.time()
        with self._lock:
            data = self._load()
            before_n = len(data["setup_codes"])
            live = [s for s in data["setup_codes"] if float(s.get("exp", 0)) > now]
            matched_idx = -1
            for i, s in enumerate(live):
                if hmac.compare_digest(str(s.get("hash", "")), want):
                    matched_idx = i
            if matched_idx >= 0:
                person = str(live.pop(matched_idx).get("person") or "")
                data["setup_codes"] = live
                self._save(data)
                return person or None
            if len(live) != before_n:
                data["setup_codes"] = live
                self._save(data)
            return None

    # -- registration (RFC 7591) ---------------------------------------------

    def register(self, meta: dict) -> dict:
        if not isinstance(meta, dict):
            raise OAuthError("invalid_client_metadata", "body must be a JSON object")
        uris = meta.get("redirect_uris")
        if not isinstance(uris, list) or not uris or len(uris) > 5:
            raise OAuthError("invalid_redirect_uri", "redirect_uris must list 1-5 URIs")
        for uri in uris:
            if not redirect_allowed(uri):
                raise OAuthError(
                    "invalid_redirect_uri",
                    "redirect URI not allowed: only Claude's own callback and "
                    "http loopback URIs are accepted")
        grant_types = meta.get("grant_types") or ["authorization_code"]
        if not isinstance(grant_types, list) or "authorization_code" not in grant_types:
            raise OAuthError("invalid_client_metadata", "authorization_code grant required")
        now = int(time.time())
        with self._lock:
            data = self._load()
            clients = data["clients"]
            used = {g.get("client_id") for g in data["grants"]}
            for cid in [c for c, rec in clients.items()
                        if c not in used and now - int(rec.get("issued", 0)) > UNUSED_CLIENT_SECONDS]:
                del clients[cid]
            if len(clients) >= MAX_CLIENTS:
                unused = sorted((c for c in clients if c not in used),
                                key=lambda c: int(clients[c].get("issued", 0)))
                if not unused:
                    raise OAuthError("invalid_client_metadata", "too many registered clients", 429)
                del clients[unused[0]]
            cid = "mcpc_" + secrets.token_urlsafe(16)
            clients[cid] = {"name": clean_name(meta.get("client_name")),
                            "redirect_uris": list(uris), "issued": now}
            self._save(data)
        return {
            "client_id": cid,
            "client_id_issued_at": now,
            "client_name": clients[cid]["name"],
            "redirect_uris": list(uris),
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }

    def client(self, client_id: str) -> dict | None:
        with self._lock:
            rec = self._load()["clients"].get(client_id or "")
            return dict(rec) if isinstance(rec, dict) else None

    # -- authorization codes -------------------------------------------------

    def issue_code(self, client_id: str, redirect_uri: str, challenge: str,
                   resource: str, person: str) -> str:
        code = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            self._codes = {k: v for k, v in self._codes.items() if v["exp"] > now}
            self._codes[hash_secret(code)] = {
                "client_id": client_id, "redirect_uri": redirect_uri,
                "challenge": challenge, "resource": resource, "person": person,
                "exp": now + CODE_SECONDS,
            }
        return code

    def redeem_code(self, code: str, client_id: str, redirect_uri: str,
                    verifier: str, resource: str) -> dict:
        with self._lock:
            rec = self._codes.pop(hash_secret(code or ""), None)
        if not rec or rec["exp"] < time.time():
            raise OAuthError("invalid_grant", "code is invalid or expired")
        if rec["client_id"] != client_id:
            raise OAuthError("invalid_grant", "code was issued to another client")
        if rec["redirect_uri"] != redirect_uri:
            raise OAuthError("invalid_grant", "redirect_uri does not match")
        if not pkce_ok(verifier, rec["challenge"]):
            raise OAuthError("invalid_grant", "PKCE verification failed")
        if resource and resource != rec["resource"]:
            raise OAuthError("invalid_target", "resource does not match the authorization")
        client = self.client(client_id)
        if not client:
            raise OAuthError("invalid_client", "unknown client", 401)
        return self._new_grant(client_id, client["name"], rec["person"], rec["resource"])

    # -- grants and tokens ---------------------------------------------------

    def _new_grant(self, client_id: str, client_name: str, person: str, resource: str) -> dict:
        access = ACCESS_PREFIX + secrets.token_urlsafe(32)
        refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
        now = int(time.time())
        with self._lock:
            data = self._load()
            grants = data["grants"]
            if len(grants) >= MAX_GRANTS:
                grants.sort(key=lambda g: g.get("refresh_exp", 0))
                del grants[: len(grants) - MAX_GRANTS + 1]
            grants.append({
                "id": secrets.token_hex(8),
                "client_id": client_id,
                "client_name": client_name,
                "person": person,
                "resource": resource,
                "created_at": now_iso(now),
                "last_used": None,
                "last_used_ts": 0,
                "access_hash": hash_secret(access),
                "access_exp": now + ACCESS_SECONDS,
                "refresh_hash": hash_secret(refresh),
                "refresh_exp": now + REFRESH_DAYS * 86400,
            })
            self._save(data)
        return self._token_response(access, refresh)

    @staticmethod
    def _token_response(access: str, refresh: str) -> dict:
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": ACCESS_SECONDS,
            "refresh_token": refresh,
            "scope": SCOPE,
        }

    def refresh(self, refresh_token: str, client_id: str, resource: str) -> dict:
        want = hash_secret(refresh_token or "")
        now = int(time.time())
        with self._lock:
            data = self._load()
            for g in data["grants"]:
                if not hmac.compare_digest(str(g.get("refresh_hash", "")), want):
                    continue
                if g.get("refresh_exp", 0) < now:
                    raise OAuthError("invalid_grant", "refresh token expired")
                if client_id and client_id != g.get("client_id"):
                    raise OAuthError("invalid_grant", "refresh token belongs to another client")
                if resource and resource != g.get("resource"):
                    raise OAuthError("invalid_target", "resource does not match the grant")
                access = ACCESS_PREFIX + secrets.token_urlsafe(32)
                g["access_hash"] = hash_secret(access)
                g["access_exp"] = now + ACCESS_SECONDS
                g["refresh_exp"] = now + REFRESH_DAYS * 86400
                g["last_used"] = now_iso(now)
                g["last_used_ts"] = now
                self._save(data)
                return self._token_response(access, refresh_token)
        raise OAuthError("invalid_grant", "refresh token is invalid or revoked")

    def verify_access(self, presented: str) -> dict | None:
        """Return grant dict if access token is valid, else None."""
        if not presented or not presented.startswith(ACCESS_PREFIX):
            return None
        want = hash_secret(presented)
        now = int(time.time())
        with self._lock:
            data = self._load()
            for g in data["grants"]:
                if hmac.compare_digest(str(g.get("access_hash", "")), want):
                    if g.get("access_exp", 0) < now:
                        return None
                    if now - int(g.get("last_used_ts") or 0) >= LAST_USED_DEBOUNCE_S:
                        g["last_used"] = now_iso(now)
                        g["last_used_ts"] = now
                        self._save(data)
                    return dict(g)
        return None

    # -- administration (owner web API) --------------------------------------

    def listing(self) -> list[dict]:
        with self._lock:
            return [{
                "id": g.get("id"),
                "person": g.get("person"),
                "client_name": g.get("client_name"),
                "created_at": g.get("created_at"),
                "last_used": g.get("last_used"),
            } for g in self._load()["grants"]]

    def revoke(self, grant_id: str) -> bool:
        with self._lock:
            data = self._load()
            kept = [g for g in data["grants"] if g.get("id") != grant_id]
            if len(kept) == len(data["grants"]):
                return False
            data["grants"] = kept
            self._save(data)
        return True

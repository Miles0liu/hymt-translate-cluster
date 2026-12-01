"""Authentication & authorization: Browser Session, optional OIDC, CSRF, API Keys, and Node Tokens."""
from collections import defaultdict, deque
import hashlib
import ipaddress
import json
import secrets
import threading
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import config as C
from . import store as S

COOKIE = "translate_session"
_SESSION_CACHE: dict[str, tuple[str, float, float]] = {}
_RATE_LOCK = threading.Lock()
_LOGIN_ATTEMPTS: dict[str, deque] = defaultdict(deque)
_KEY_BUCKETS: dict[str, deque] = defaultdict(deque)
_FAIL_BUCKETS: dict[str, deque] = defaultdict(deque)


def _trusted_peer(peer_host: str) -> bool:
    try:
        peer = ipaddress.ip_address(peer_host)
        return any(peer in ipaddress.ip_network(v, strict=False) for v in C.TRUSTED_PROXY_IPS)
    except ValueError:
        return False


def client_ip(request: Request) -> str:
    peer_host = request.client.host if request.client else "127.0.0.1"
    if _trusted_peer(peer_host):
        real_ip = request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if real_ip:
            return real_ip
    return peer_host


def is_secure(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    peer_host = request.client.host if request.client else "127.0.0.1"
    return _trusted_peer(peer_host) and request.headers.get("x-forwarded-proto") == "https"


def expected_username() -> str:
    auth_file = C.DATA_DIR / "auth.json"
    if auth_file.exists():
        try:
            u = json.loads(auth_file.read_text("utf-8")).get("username")
            if isinstance(u, str) and u.strip():
                return u.strip()
        except (OSError, ValueError):
            pass
    return C.AUTH_USERNAME


def has_session(request: Request) -> bool:
    if not C.AUTH_REQUIRED:
        return True
    token = request.cookies.get(COOKIE, "")
    if not 32 <= len(token) <= 128:
        return False
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    root = str(C.DATA_DIR)
    cached = _SESSION_CACHE.get(digest)
    if cached and cached[0] == root and cached[1] > now and now - cached[2] < 30:
        return True
    with S.rdb() as c:
        row = c.execute("SELECT expires FROM sessions WHERE token=? AND expires>?", (digest, now)).fetchone()
    if row:
        if len(_SESSION_CACHE) > 256:
            _SESSION_CACHE.clear()
        _SESSION_CACHE[digest] = (root, float(row[0]), now)
        return True
    _SESSION_CACHE.pop(digest, None)
    return False


def issue_session(request: Request, subject: str | None = None) -> JSONResponse:
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    expires = now + 86400 * 7
    with S.db() as c:
        c.execute("DELETE FROM sessions WHERE expires<?", (now,))
        c.execute("INSERT INTO sessions(token, expires) VALUES(?, ?)", (digest, expires))
    _SESSION_CACHE[digest] = (str(C.DATA_DIR), expires, now)
    response = JSONResponse({"ok": True, "authenticated": True, "username": subject or expected_username()})
    response.set_cookie(
        COOKIE,
        token,
        httponly=True,
        samesite="strict",
        secure=is_secure(request),
        max_age=86400 * 7,
        path="/",
    )
    return response


def clear_session(request: Request) -> JSONResponse:
    token = request.cookies.get(COOKIE, "")
    if token:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        _SESSION_CACHE.pop(digest, None)
        with S.db() as c:
            c.execute("DELETE FROM sessions WHERE token=?", (digest,))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict", secure=is_secure(request))
    return resp


def verify_local_password(ip: str, username: str, password: str) -> bool:
    now = time.time()
    with _RATE_LOCK:
        q = _LOGIN_ATTEMPTS[ip]
        while q and q[0] < now - 300:
            q.popleft()
        if len(q) >= 10:
            raise HTTPException(429, "登录尝试过于频繁，请 5 分钟后再试。")

    ok = False
    target_user = expected_username()
    if secrets.compare_digest(username.strip(), target_user) and isinstance(password, str) and 1 <= len(password) <= 256:
        auth_file = C.DATA_DIR / "auth.json"
        if auth_file.exists():
            try:
                cfg = json.loads(auth_file.read_text("utf-8"))
                salt, expected = cfg["password_hash"].split(":", 1)
                actual = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
                ok = secrets.compare_digest(actual, expected)
            except (OSError, ValueError, KeyError):
                ok = False
        elif C.ADMIN_PASSWORD:
            ok = secrets.compare_digest(password, C.ADMIN_PASSWORD)

    if not ok:
        with _RATE_LOCK:
            _LOGIN_ATTEMPTS[ip].append(now)
    return ok


def valid_owner(subject: str) -> bool:
    return isinstance(subject, str) and secrets.compare_digest(subject, expected_username())


def verify_csrf(request: Request) -> None:
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    sec_site = request.headers.get("sec-fetch-site", "")
    if sec_site and sec_site not in ("same-origin", "none"):
        raise HTTPException(403, "跨站请求已被拒绝 (Sec-Fetch-Site)")
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
        allowed_hosts = {host, host.split(":")[0]}
        if C.CANONICAL_HOST:
            allowed_hosts.add(C.CANONICAL_HOST)
            if "." in C.CANONICAL_HOST:
                head, tail = C.CANONICAL_HOST.split(".", 1)
                allowed_hosts.add(f"{head}-t.{tail}")
        if parsed.hostname not in allowed_hosts:
            raise HTTPException(403, "跨站请求来源不匹配 (Origin)")


def require_admin(request: Request) -> None:
    if not has_session(request):
        raise HTTPException(401, "未登录管理后台")
    verify_csrf(request)


def extract_api_key(request: Request, body_key: str | None = None) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    for hdr in ("x-api-key", "x-auth-token", "api-key"):
        val = request.headers.get(hdr, "").strip()
        if val:
            return val
    for qp in ("token", "key", "api_key"):
        val = request.query_params.get(qp, "").strip()
        if val:
            return val
    return body_key.strip() if body_key else ""


def require_api_key(request: Request, body_key: str | None = None) -> dict:
    raw = extract_api_key(request, body_key)
    ip = client_ip(request)
    now = time.time()

    if not raw:
        if has_session(request):
            verify_csrf(request)
            return {"id": "web_session", "name": "Web 控制台会话", "rpm_limit": 300}
        raise HTTPException(
            status_code=401,
            detail={"error": {"message": "Missing API key. Provide Authorization: Bearer sk-...", "type": "authentication_error"}},
        )

    with _RATE_LOCK:
        fq = _FAIL_BUCKETS[ip]
        while fq and fq[0] < now - 60:
            fq.popleft()
        if len(fq) >= 30:
            raise HTTPException(429, {"error": {"message": "Too many invalid API key attempts", "type": "rate_limit_error"}})

    with S.rdb() as c:
        row = c.execute("SELECT id, name, enabled, rpm_limit FROM api_keys WHERE key_hash=?", (S.key_hash(raw),)).fetchone()

    if not row or not row["enabled"]:
        with _RATE_LOCK:
            _FAIL_BUCKETS[ip].append(now)
        raise HTTPException(
            status_code=401,
            detail={"error": {"message": "Invalid or disabled API key", "type": "authentication_error"}},
        )

    rpm = max(10, int(row["rpm_limit"] or 240))
    with _RATE_LOCK:
        kq = _KEY_BUCKETS[row["id"]]
        while kq and kq[0] < now - 60:
            kq.popleft()
        if len(kq) >= rpm:
            raise HTTPException(
                status_code=429,
                detail={"error": {"message": f"Rate limit exceeded ({rpm} RPM)", "type": "rate_limit_error"}},
            )
        kq.append(now)

    return dict(row)


def record_key_usage(key_id: str, chars: int, tokens: int) -> None:
    if not key_id or key_id == "web_session":
        return
    try:
        with S.db() as c:
            c.execute(
                """
                UPDATE api_keys
                SET total_requests = total_requests + 1,
                    total_chars = total_chars + ?,
                    total_tokens = total_tokens + ?,
                    last_used_at = ?
                WHERE id = ?
                """,
                (max(0, chars), max(0, tokens), time.time(), key_id),
            )
    except Exception:
        pass


def verify_node_token(token: str) -> bool:
    if not token:
        return False
    expected = S.load_cluster_secrets().get("node_token", "")
    return bool(expected) and secrets.compare_digest(token.strip(), expected)

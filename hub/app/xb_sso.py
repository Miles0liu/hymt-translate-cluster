"""Optional OIDC relying party (Authorization Code + S256 PKCE + RS256 ID token)."""
import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import ssl
import time
from urllib.parse import unquote, urlencode, urlsplit

import httpx
import jwt

from . import config as C

COOKIE = "xb_sso_binding"
COOKIE_PATH = "/api/auth/sso"
LIFETIME = 300


class SSOError(Exception):
    def __init__(self, message="统一登录未完成，请重试或使用本应用账号。", status=400):
        super().__init__(message)
        self.status = status


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def safe_next(value: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        return "/"
    decoded = unquote(value)
    if (
        not decoded.startswith("/")
        or decoded.startswith("//")
        or "\\" in decoded
        or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
    ):
        return "/"
    if urlsplit(decoded).path.startswith("/api/"):
        return "/"
    return value


class SSO:
    def __init__(self, config: dict, database: Path, transport=None):
        self.config = config
        self.database = Path(database)
        self.transport = transport
        for name in ("issuer", "client_id", "client_secret", "redirect_uri", "subject", "local_subject"):
            if not isinstance(config.get(name), str) or not config[name]:
                raise SSOError("统一登录配置不完整，请使用本应用账号。", 503)
        issuer = urlsplit(config["issuer"])
        callback = urlsplit(config["redirect_uri"])
        for value in (issuer, callback):
            if value.scheme != "https" or not value.hostname or value.username or value.password or value.query or value.fragment:
                raise SSOError("统一登录地址配置无效。", 503)
        if callback.path != COOKIE_PATH + "/callback":
            raise SSOError("统一登录回调配置无效。", 503)
        self.host = callback.netloc
        self.idp_origin = (issuer.scheme, issuer.netloc)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS oidc_transactions (
                state_hash TEXT PRIMARY KEY, binding_hash TEXT NOT NULL,
                nonce TEXT NOT NULL, verifier TEXT NOT NULL, return_to TEXT NOT NULL,
                expires INTEGER NOT NULL)"""
            )
        try:
            os.chmod(self.database, 0o600)
        except OSError:
            pass

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.database, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def client(self):
        verify = ssl.create_default_context(cafile=C.OIDC_CA_FILE or None)
        return httpx.Client(timeout=10, follow_redirects=False, trust_env=False, verify=verify, transport=self.transport)

    def check_host(self, host: str):
        normalized = host.split(":", 1)[0]
        expected_host = self.host.split(":", 1)[0]
        if normalized != expected_host:
            raise SSOError("请从应用的正式 HTTPS 地址使用统一登录。", 403)

    def document(self, client, url: str) -> dict:
        value = urlsplit(url)
        if (value.scheme, value.netloc) != self.idp_origin or value.username or value.fragment:
            raise SSOError("认证中心地址不匹配。", 503)
        response = client.get(url)
        if response.status_code != 200 or len(response.content) > 1048576:
            raise SSOError("认证中心暂时不可用，请使用本应用账号。", 503)
        body = response.json()
        if not isinstance(body, dict):
            raise SSOError()
        return body

    def metadata(self, client) -> dict:
        issuer = self.config["issuer"]
        body = self.document(client, issuer.rstrip("/") + "/.well-known/openid-configuration")
        if body.get("issuer") != issuer or "S256" not in body.get("code_challenge_methods_supported", []):
            raise SSOError("认证中心配置不匹配。", 503)
        for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            uri = urlsplit(body.get(field, ""))
            if (uri.scheme, uri.netloc) != self.idp_origin or uri.username or uri.query or uri.fragment:
                raise SSOError("认证中心地址不匹配。", 503)
        return body

    def start(self, host: str, return_to: str = "/") -> dict:
        self.check_host(host)
        with self.client() as client:
            metadata = self.metadata(client)
        state, binding, nonce, verifier = [secrets.token_urlsafe(32) for _ in range(4)]
        now = int(time.time())
        with self.db() as db:
            db.execute("DELETE FROM oidc_transactions WHERE expires < ?", (now,))
            if db.execute("SELECT COUNT(*) FROM oidc_transactions").fetchone()[0] >= 512:
                raise SSOError("登录请求过多，请稍后重试。", 429)
            db.execute(
                "INSERT INTO oidc_transactions VALUES(?,?,?,?,?,?)",
                (digest(state), digest(binding), nonce, verifier, safe_next(return_to), now + LIFETIME),
            )
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.config["client_id"],
                "redirect_uri": self.config["redirect_uri"],
                "scope": "openid profile",
                "state": state,
                "nonce": nonce,
                "code_challenge": b64(hashlib.sha256(verifier.encode()).digest()),
                "code_challenge_method": "S256",
            }
        )
        return {"url": metadata["authorization_endpoint"] + "?" + query, "binding": binding}

    def consume(self, state: str, binding: str):
        if not all(isinstance(x, str) and 32 <= len(x) <= 128 for x in (state, binding)):
            raise SSOError("登录请求已失效，请重新登录。")
        with self.db() as db:
            row = db.execute(
                """DELETE FROM oidc_transactions
                WHERE state_hash=? AND binding_hash=? AND expires>=? RETURNING *""",
                (digest(state), digest(binding), int(time.time())),
            ).fetchone()
        if row is None:
            raise SSOError("登录请求已失效，请重新登录。")
        return row

    def validate_token(self, token: str, keys: dict, nonce: str, access_token: str) -> str:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise SSOError()
        candidates = [
            k
            for k in keys.get("keys", [])
            if k.get("kid") == header["kid"]
            and k.get("kty") == "RSA"
            and k.get("use", "sig") == "sig"
            and k.get("alg", "RS256") == "RS256"
        ]
        if len(candidates) != 1:
            raise SSOError()
        key = jwt.PyJWK.from_dict(candidates[0], algorithm="RS256")
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            issuer=self.config["issuer"],
            audience=self.config["client_id"],
            leeway=30,
            options={"require": ["iss", "aud", "sub", "exp", "iat", "nonce"]},
        )
        if not isinstance(claims["nonce"], str) or not hmac.compare_digest(claims["nonce"], nonce):
            raise SSOError()
        audience = claims["aud"]
        if ("azp" in claims or isinstance(audience, list) and len(audience) > 1) and claims.get("azp") != self.config["client_id"]:
            raise SSOError()
        if "at_hash" in claims:
            expected = b64(hashlib.sha256(access_token.encode()).digest()[:16])
            if not isinstance(claims["at_hash"], str) or not hmac.compare_digest(claims["at_hash"], expected):
                raise SSOError()
        if claims["sub"] != self.config["subject"]:
            raise SSOError("此统一账号未获准访问本应用。", 403)
        return self.config["local_subject"]

    def finish(self, host: str, state: str, binding: str, code: str) -> dict:
        self.check_host(host)
        row = self.consume(state, binding)
        if not isinstance(code, str) or not 1 <= len(code) <= 4096:
            raise SSOError()
        with self.client() as client:
            metadata = self.metadata(client)
            response = client.post(
                metadata["token_endpoint"],
                auth=(self.config["client_id"], self.config["client_secret"]),
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.config["redirect_uri"],
                    "code_verifier": row["verifier"],
                },
            )
            if response.status_code != 200 or len(response.content) > 1048576:
                raise SSOError()
            token = response.json()
            keys = self.document(client, metadata["jwks_uri"])
        subject = self.validate_token(token["id_token"], keys, row["nonce"], token.get("access_token", ""))
        return {"subject": subject, "return_to": safe_next(row["return_to"])}


def configured(database: Path):
    path = C.OIDC_CONFIG_FILE
    if not path or not Path(path).exists():
        return None
    return SSO(json.loads(Path(path).read_text("utf-8")), database)

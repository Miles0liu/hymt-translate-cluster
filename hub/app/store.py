"""SQLite persistence layer: sessions, API keys, settings, node backoff configs, cache, and async jobs."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time

from . import config as C

_INIT_LOCK = threading.Lock()
_INITIALIZED = False

DEFAULT_DEV_PROMPT = (
    "将以下软件开发与AI代理界面文本翻译为自然、准确的简体中文。"
    "保留所有英文代码标识符、函数名、文件名、路径、命令（如 cargo test）、"
    "产品/专有名词以及 Markdown/代码块格式不翻译；"
    "如原文末尾以省略号截断，请如实截断不要脑补续写。"
    "只需要输出翻译后的结果，不要额外解释：\n\n"
)

DEFAULT_GENERAL_PROMPT = (
    "将以下文本准确、自然地翻译为{target_name}。"
    "保留原有的段落、列表和 Markdown 格式，只输出译文，不要额外解释：\n\n"
)

DEFAULT_BACKOFF_POLICY = {
    "enabled": True,
    "allow_on_battery": False,
    "min_free_ram_mb": 2400,
    "min_free_vram_mb": 2200,
    "max_gpu_util_pct": 80,
    "max_cpu_util_pct": 85,
    "trigger_seconds": 9,
    "recover_seconds": 15,
    "unload_on_backoff": True,
}

DEFAULT_SETTINGS = {
    "default_mode": "dev",
    "dev_prompt": DEFAULT_DEV_PROMPT,
    "general_prompt": DEFAULT_GENERAL_PROMPT,
    "cache_enabled": True,
    "cpu_fallback_enabled": True,
    "cpu_fallback_idle_sec": 300,
    "node_idle_unload_sec": 600,
    "cold_start_timeout_sec": 90,
    "rate_limit_rpm": 240,
    "allow_model_alias": True,
    "default_backoff_policy": DEFAULT_BACKOFF_POLICY,
}


def sanitize_backoff_policy(raw: dict | None, base: dict | None = None) -> dict:
    p = dict(DEFAULT_BACKOFF_POLICY if base is None else base)
    if not isinstance(raw, dict):
        return p
    if "enabled" in raw:
        p["enabled"] = bool(raw["enabled"])
    if "allow_on_battery" in raw:
        p["allow_on_battery"] = bool(raw["allow_on_battery"])
    if "unload_on_backoff" in raw:
        p["unload_on_backoff"] = bool(raw["unload_on_backoff"])
    for key, lo, hi in (
        ("min_free_ram_mb", 512, 65536),
        ("min_free_vram_mb", 512, 65536),
        ("max_gpu_util_pct", 20, 100),
        ("max_cpu_util_pct", 20, 100),
        ("trigger_seconds", 3, 120),
        ("recover_seconds", 3, 300),
    ):
        if key in raw and raw[key] is not None:
            try:
                p[key] = max(lo, min(hi, int(raw[key])))
            except (TypeError, ValueError):
                pass
    return p


def key_hash(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def mask_key(raw_key: str) -> str:
    if len(raw_key) <= 10:
        return raw_key[:2] + "***" + raw_key[-2:]
    return raw_key[:8] + "..." + raw_key[-4:]


def load_cluster_secrets() -> dict:
    for candidate in (C.CLUSTER_SECRETS_PATH, C.DATA_DIR / "cluster-secrets.json"):
        if candidate.exists():
            data = json.loads(candidate.read_text("utf-8"))
            if C.ENV_PRIMARY_API_KEY:
                data["primary_api_key"] = C.ENV_PRIMARY_API_KEY
            if C.ENV_LEGACY_API_KEY:
                data["legacy_api_key"] = C.ENV_LEGACY_API_KEY
            if C.ENV_NODE_TOKEN:
                data["node_token"] = C.ENV_NODE_TOKEN
            return data

    data = {
        "primary_api_key": C.ENV_PRIMARY_API_KEY or ("sk-mt-" + secrets.token_urlsafe(24)),
        "legacy_api_key": C.ENV_LEGACY_API_KEY,
        "node_token": C.ENV_NODE_TOKEN or ("mtnode_" + secrets.token_urlsafe(32)),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    C.DATA_DIR.mkdir(parents=True, exist_ok=True)
    target = C.DATA_DIR / "cluster-secrets.json"
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return data


def _ensure_local_auth_file() -> None:
    """Seed /data/auth.json from ADMIN_PASSWORD env var if no auth.json exists yet."""
    auth_file = C.DATA_DIR / "auth.json"
    if auth_file.exists() or not C.ADMIN_PASSWORD:
        return
    salt = secrets.token_bytes(16)
    pw_hash = salt.hex() + ":" + hashlib.scrypt(
        C.ADMIN_PASSWORD.encode("utf-8"), salt=salt, n=16384, r=8, p=1
    ).hex()
    auth_file.write_text(
        json.dumps({"username": C.AUTH_USERNAME, "password_hash": pw_hash}, indent=2) + "\n",
        encoding="utf-8",
    )
    try:
        os.chmod(auth_file, 0o600)
    except OSError:
        pass


def init_db() -> None:
    global _INITIALIZED
    if _INITIALIZED:
        return
    with _INIT_LOCK:
        if _INITIALIZED:
            return
        C.DATA_DIR.mkdir(parents=True, exist_ok=True)
        (C.DATA_DIR / "sqlite-tmp").mkdir(parents=True, exist_ok=True)
        _ensure_local_auth_file()

        conn = sqlite3.connect(C.DB_PATH, timeout=15)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        token TEXT PRIMARY KEY,
                        expires REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS api_keys (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        key_hash TEXT UNIQUE NOT NULL,
                        key_preview TEXT NOT NULL,
                        raw_key TEXT,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        rpm_limit INTEGER NOT NULL DEFAULT 240,
                        total_requests INTEGER NOT NULL DEFAULT 0,
                        total_chars INTEGER NOT NULL DEFAULT 0,
                        total_tokens INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL,
                        last_used_at REAL
                    );
                    CREATE TABLE IF NOT EXISTS translation_cache (
                        cache_key TEXT PRIMARY KEY,
                        source_lang TEXT NOT NULL,
                        target_lang TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        source_text TEXT NOT NULL,
                        translated_text TEXT NOT NULL,
                        backend TEXT NOT NULL,
                        hit_count INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL,
                        last_hit_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS async_jobs (
                        job_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        source_lang TEXT NOT NULL,
                        target_lang TEXT NOT NULL,
                        allow_fallback INTEGER NOT NULL DEFAULT 0,
                        webhook_url TEXT,
                        total_items INTEGER NOT NULL,
                        completed_items INTEGER NOT NULL DEFAULT 0,
                        backend_used TEXT,
                        input_json TEXT NOT NULL,
                        output_json TEXT,
                        error TEXT,
                        created_at REAL NOT NULL,
                        started_at REAL,
                        finished_at REAL
                    );
                    CREATE INDEX IF NOT EXISTS idx_async_jobs_status_created
                        ON async_jobs(status, created_at);
                    CREATE TABLE IF NOT EXISTS request_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL NOT NULL,
                        endpoint TEXT NOT NULL,
                        backend TEXT NOT NULL,
                        status_code INTEGER NOT NULL,
                        latency_ms REAL NOT NULL,
                        chars_in INTEGER NOT NULL DEFAULT 0,
                        tokens_out INTEGER NOT NULL DEFAULT 0,
                        cache_hit INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS idx_request_logs_ts ON request_logs(ts);
                    CREATE TABLE IF NOT EXISTS node_configs (
                        node_id TEXT PRIMARY KEY,
                        priority INTEGER NOT NULL DEFAULT 100,
                        paused INTEGER NOT NULL DEFAULT 0,
                        idle_unload_sec INTEGER NOT NULL DEFAULT 600,
                        allow_on_battery INTEGER NOT NULL DEFAULT 0,
                        backoff_json TEXT,
                        updated_at REAL NOT NULL
                    );
                    """
                )
                # Lightweight schema migration for existing v1.0 DBs
                cols = {row[1] for row in conn.execute("PRAGMA table_info(node_configs)").fetchall()}
                if "backoff_json" not in cols:
                    conn.execute("ALTER TABLE node_configs ADD COLUMN backoff_json TEXT")

                for k, v in DEFAULT_SETTINGS.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)",
                        (k, json.dumps(v, ensure_ascii=False)),
                    )

                secrets_cfg = load_cluster_secrets()
                now = time.time()
                primary = secrets_cfg.get("primary_api_key", "")
                if primary:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO api_keys
                        (id, name, key_hash, key_preview, raw_key, enabled, rpm_limit, created_at)
                        VALUES (?, ?, ?, ?, ?, 1, 300, ?)
                        """,
                        ("key_primary", "默认主密钥 (Primary)", key_hash(primary), mask_key(primary), primary, now),
                    )
                legacy = secrets_cfg.get("legacy_api_key", "")
                if legacy:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO api_keys
                        (id, name, key_hash, key_preview, raw_key, enabled, rpm_limit, created_at)
                        VALUES (?, ?, ?, ?, ?, 1, 240, ?)
                        """,
                        ("key_legacy", "兼容密钥 (Legacy)", key_hash(legacy), mask_key(legacy), legacy, now),
                    )
                conn.execute("UPDATE async_jobs SET status='queued' WHERE status='running'")
        finally:
            conn.close()
        try:
            os.chmod(C.DB_PATH, 0o600)
        except OSError:
            pass
        _INITIALIZED = True


def reset_init_for_tests() -> None:
    global _INITIALIZED
    _INITIALIZED = False


@contextmanager
def db():
    init_db()
    conn = sqlite3.connect(C.DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


@contextmanager
def rdb():
    init_db()
    conn = sqlite3.connect(C.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def get_settings() -> dict:
    out = dict(DEFAULT_SETTINGS)
    with rdb() as c:
        for row in c.execute("SELECT key, value FROM settings"):
            try:
                out[row["key"]] = json.loads(row["value"])
            except ValueError:
                out[row["key"]] = row["value"]
    out["default_backoff_policy"] = sanitize_backoff_policy(out.get("default_backoff_policy"))
    return out


def update_settings(patch: dict) -> dict:
    allowed = set(DEFAULT_SETTINGS.keys())
    with db() as c:
        for k, v in patch.items():
            if k not in allowed:
                continue
            if k == "default_backoff_policy":
                v = sanitize_backoff_policy(v)
            c.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, json.dumps(v, ensure_ascii=False)),
            )
    return get_settings()


def lookup_cache(mode: str, source_lang: str, target_lang: str, text: str) -> dict | None:
    digest = hashlib.sha256(f"{mode}|{source_lang.lower()}|{target_lang.lower()}|{text}".encode("utf-8")).hexdigest()
    now = time.time()
    with db() as c:
        row = c.execute(
            "SELECT translated_text, backend FROM translation_cache WHERE cache_key=?",
            (digest,),
        ).fetchone()
        if not row:
            return None
        c.execute(
            "UPDATE translation_cache SET hit_count = hit_count + 1, last_hit_at = ? WHERE cache_key = ?",
            (now, digest),
        )
        return {"cache_key": digest, "text": row["translated_text"], "backend": row["backend"]}


def store_cache(mode: str, source_lang: str, target_lang: str, text: str, translated: str, backend: str) -> None:
    if not text or not translated or len(text) > 32000:
        return
    digest = hashlib.sha256(f"{mode}|{source_lang.lower()}|{target_lang.lower()}|{text}".encode("utf-8")).hexdigest()
    now = time.time()
    with db() as c:
        c.execute(
            """
            INSERT INTO translation_cache
            (cache_key, source_lang, target_lang, mode, source_text, translated_text, backend, hit_count, created_at, last_hit_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                translated_text=excluded.translated_text,
                backend=excluded.backend,
                last_hit_at=excluded.last_hit_at
            """,
            (digest, source_lang.lower(), target_lang.lower(), mode, text, translated, backend, now, now),
        )


def log_request(
    endpoint: str,
    backend: str,
    status_code: int,
    latency_ms: float,
    chars_in: int = 0,
    tokens_out: int = 0,
    cache_hit: bool = False,
) -> None:
    now = time.time()
    try:
        with db() as c:
            c.execute(
                """
                INSERT INTO request_logs(ts, endpoint, backend, status_code, latency_ms, chars_in, tokens_out, cache_hit)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (now, endpoint, backend, status_code, round(latency_ms, 2), chars_in, tokens_out, 1 if cache_hit else 0),
            )
            if secrets.randbelow(100) == 0:
                c.execute("DELETE FROM request_logs WHERE ts < ?", (now - 7 * 86400,))
    except sqlite3.Error:
        pass

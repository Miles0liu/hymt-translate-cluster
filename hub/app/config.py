"""Centralized environment configuration (supports both generic self-hosting and reverse-proxy SSO)."""
import os
from pathlib import Path


def _env_first(*names: str, default: str = "") -> str:
    for name in names:
        val = os.getenv(name)
        if val is not None and val != "":
            return val
    return default


APP_TITLE = _env_first("APP_TITLE", default="Hy-MT2 Translate Hub")
DATA_DIR = Path(_env_first("DATA_DIR", default="/data"))
DB_PATH = DATA_DIR / "translate.db"
CLUSTER_SECRETS_PATH = Path(_env_first("CLUSTER_SECRETS_FILE", default=str(DATA_DIR / "cluster-secrets.json")))

WEB_PORT = int(_env_first("TRANSLATE_WEB_PORT", "PORT", default="9189"))
WEB_BIND = _env_first("TRANSLATE_WEB_BIND", "HOST", default="0.0.0.0")

AUTH_REQUIRED = _env_first("AUTH_REQUIRED", "XB_AUTH_REQUIRED", default="1") != "0"
AUTH_USERNAME = _env_first("AUTH_USERNAME", default="admin")
ADMIN_PASSWORD = _env_first("ADMIN_PASSWORD", default="")

CANONICAL_HOST = _env_first("CANONICAL_HOST", "XB_CANONICAL_HOST", default="")
TRUSTED_PROXY_IPS = [
    x.strip()
    for x in _env_first("TRUSTED_PROXY_IPS", "XB_TRUSTED_PROXY_IPS", default="127.0.0.1/32").split(",")
    if x.strip()
]

OIDC_CONFIG_FILE = _env_first("OIDC_CONFIG_FILE", "XB_SSO_CONFIG", default="")
OIDC_CA_FILE = _env_first("OIDC_CA_FILE", "XB_SSO_CA_FILE", default="")

LINGUASPARK_BIN = Path(_env_first("LINGUASPARK_BIN", default="/usr/local/bin/linguaspark-server"))
LINGUASPARK_MODELS_DIR = Path(_env_first("LINGUASPARK_MODELS_DIR", default="/app/models"))
LINGUASPARK_PORT = int(_env_first("LINGUASPARK_PORT", default="13189"))

ENV_PRIMARY_API_KEY = _env_first("PRIMARY_API_KEY", default="")
ENV_LEGACY_API_KEY = _env_first("LEGACY_API_KEY", default="")
ENV_NODE_TOKEN = _env_first("NODE_TOKEN", default="")

"""FastAPI adapter exchanging OIDC identity for native browser session."""
from functools import lru_cache
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import config as C
from .xb_sso import COOKIE, COOKIE_PATH, LIFETIME, SSOError, configured


def make_sso_router(*, database, issue_session, valid_subject, local_login="/login?local=1"):
    router = APIRouter(prefix="/api/auth/sso")

    @lru_cache(maxsize=1)
    def service():
        return configured(database())

    def failure(status=400):
        response = HTMLResponse(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>统一登录 - {C.APP_TITLE}</title>'
            '<style>body{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}'
            'main{background:#1e293b;padding:32px;border-radius:16px;border:1px solid #334155;max-width:420px;text-align:center}'
            'a{display:inline-block;margin:8px;padding:10px 18px;border-radius:8px;text-decoration:none;font-weight:600}'
            '.primary{background:#3b82f6;color:#fff}.secondary{background:#334155;color:#e2e8f0}</style>'
            '<main><h2>统一登录未完成</h2>'
            '<p>请重新尝试，或使用本应用账号密码登录。</p>'
            '<p><a class="primary" href="/api/auth/sso/start">重新统一登录</a>'
            f'<a class="secondary" href="{local_login}">使用备用密码</a></p></main></html>',
            status_code=status,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )
        response.delete_cookie(COOKIE, path=COOKIE_PATH, secure=True, httponly=True, samesite="lax")
        return response

    @router.get("/status")
    def status():
        try:
            sso = service()
            issuer = urlsplit(sso.config["issuer"]) if sso else None
            return {
                "enabled": bool(sso),
                "login_url": sso.config["redirect_uri"].rsplit("/", 1)[0] + "/start" if sso else None,
                "account_url": f"{issuer.scheme}://{issuer.netloc}/if/user/#/settings" if issuer else None,
            }
        except Exception:
            return {"enabled": False}

    @router.get("/start")
    def start(request: Request):
        try:
            sso = service()
            if not sso:
                return failure(404)
            result = sso.start(request.headers.get("host", ""), request.query_params.get("next", "/"))
            response = RedirectResponse(
                result["url"],
                status_code=303,
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )
            response.set_cookie(
                COOKIE, result["binding"], max_age=LIFETIME, secure=True, httponly=True, samesite="lax", path=COOKIE_PATH
            )
            return response
        except Exception as exc:
            return failure(exc.status if isinstance(exc, SSOError) else 503)

    @router.get("/callback")
    def callback(request: Request):
        try:
            sso = service()
            if not sso:
                return failure(404)
            if any(len(request.query_params.getlist(key)) != 1 for key in ("state", "code")):
                return failure()
            result = sso.finish(
                request.headers.get("host", ""),
                request.query_params["state"],
                request.cookies.get(COOKIE, ""),
                request.query_params["code"],
            )
            if not valid_subject(result["subject"]):
                return failure(403)
            session = issue_session(request, result["subject"])
            response = RedirectResponse(
                result["return_to"],
                status_code=303,
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )
            for name, value in session.raw_headers:
                if name == b"set-cookie":
                    response.raw_headers.append((name, value))
            response.delete_cookie(COOKIE, path=COOKIE_PATH, secure=True, httponly=True, samesite="lax")
            return response
        except Exception as exc:
            return failure(exc.status if isinstance(exc, SSOError) else 503)

    return router

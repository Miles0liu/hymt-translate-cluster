"""FastAPI entrypoint for Hy-MT2 Distributed Translation Hub & Multi-Protocol Gateway."""
from contextlib import asynccontextmanager
from html import escape
import json
from pathlib import Path
import secrets
import time
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import auth as A
from . import config as C
from . import fallback as FB
from . import nodes as N
from . import prompts as P
from . import queue_worker as QW
from . import store as S
from .xb_sso import configured as sso_configured
from .xb_sso_api import make_sso_router

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    S.init_db()
    await FB.FALLBACK.start_watchdog()
    await QW.JOBS.start()
    yield
    await FB.FALLBACK.unload()


app = FastAPI(
    title=C.APP_TITLE,
    version="1.1.1",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(
    make_sso_router(
        database=lambda: C.DB_PATH,
        issue_session=A.issue_session,
        valid_subject=A.valid_owner,
        local_login="/login?local=1",
    )
)


def _render_login_html() -> str:
    sso_enabled = bool(sso_configured(C.DB_PATH))
    title = escape(C.APP_TITLE)
    default_user = escape(A.expected_username())
    sso_block = (
        '<a class="btn btn-sso" href="/api/auth/sso/start?next=/">使用统一身份登录 (OIDC SSO / Passkey)</a>'
        '<div class="divider">或者</div>'
        if sso_enabled
        else ""
    )
    open_attr = "" if sso_enabled else "open"
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · {title}</title>
<style>
  :root{{--bg:#090e1a;--card:#121b2e;--border:#233250;--txt:#f1f5f9;--muted:#94a3b8;--pri:#3b82f6;--pri-h:#2563eb}}
  *{{box-sizing:border-box}}
  body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:radial-gradient(circle at 20% 15%,#172554 0%,#090e1a 60%);color:var(--txt);padding:16px}}
  .card{{width:100%;max-width:410px;background:var(--card);border:1px solid var(--border);border-radius:18px;padding:32px 28px;box-shadow:0 24px 48px rgba(0,0,0,.45)}}
  .logo{{display:flex;align-items:center;gap:10px;font-size:20px;font-weight:700;margin-bottom:6px}}
  .badge{{font-size:11px;padding:3px 8px;border-radius:99px;background:rgba(59,130,246,.18);color:#60a5fa;border:1px solid rgba(59,130,246,.35)}}
  p.sub{{margin:0 0 22px;color:var(--muted);font-size:13.5px;line-height:1.5}}
  .btn{{display:flex;align-items:center;justify-content:center;width:100%;padding:11px 16px;border-radius:10px;border:none;font-size:14.5px;font-weight:600;cursor:pointer;text-decoration:none;transition:.15s}}
  .btn-sso{{background:var(--pri);color:#fff}}.btn-sso:hover{{background:var(--pri-h)}}
  .divider{{display:flex;align-items:center;gap:12px;margin:18px 0;color:var(--muted);font-size:12px}}
  .divider::before,.divider::after{{content:"";flex:1;height:1px;background:var(--border)}}
  label{{display:block;font-size:12.5px;color:var(--muted);margin:12px 0 6px}}
  input{{width:100%;padding:10px 12px;border-radius:9px;border:1px solid var(--border);background:#0b1120;color:var(--txt);font-size:14px;outline:none}}
  input:focus{{border-color:var(--pri)}}
  .btn-local{{margin-top:16px;background:#1e293b;color:var(--txt);border:1px solid var(--border)}}.btn-local:hover{{background:#283548}}
  .err{{margin-top:12px;padding:9px 12px;border-radius:8px;background:rgba(239,68,68,.15);border:1px solid rgba(239,68,68,.35);color:#fca5a5;font-size:13px;display:none}}
  details summary{{cursor:pointer;color:var(--muted);font-size:13px;text-align:center;list-style:none}}
  details summary::-webkit-details-marker{{display:none}}
</style>
</head>
<body>
<div class="card">
  <div class="logo">⚡ {title} <span class="badge">Hy-MT2-1.8B</span></div>
  <p class="sub">Mac Metal + Windows CUDA 分布式 GPU 翻译与多协议大模型网关</p>
  {sso_block}
  <details id="localBox" {open_attr}>
    <summary>{'使用账号密码登录' if sso_enabled else '管理员密码登录'}</summary>
    <form id="loginForm">
      <label>用户名</label>
      <input name="username" value="{default_user}" autocomplete="username" required>
      <label>密码</label>
      <input name="password" type="password" autocomplete="current-password" placeholder="输入管理密码" required>
      <button type="submit" class="btn btn-local">登录控制台</button>
      <div id="errBox" class="err"></div>
    </form>
  </details>
</div>
<script>
  if (new URLSearchParams(location.search).get("local") === "1" || location.port === "20000") {{
    document.getElementById("localBox").open = true;
  }}
  document.getElementById("loginForm").addEventListener("submit", async (e) => {{
    e.preventDefault();
    const err = document.getElementById("errBox");
    err.style.display = "none";
    const fd = new FormData(e.target);
    const r = await fetch("/api/auth/login", {{
      method: "POST",
      headers: {{"Content-Type": "application/json"}},
      body: JSON.stringify({{username: fd.get("username"), password: fd.get("password")}})
    }});
    const j = await r.json().catch(() => ({{}}));
    if (r.ok && j.ok) {{ location.href = "/"; }}
    else {{ err.textContent = j.detail || "账号或密码错误"; err.style.display = "block"; }}
  }});
</script>
</body>
</html>"""


@app.get("/health")
@app.get("/api/health")
def health():
    return {"ok": True, "service": "hymt-translate-hub", "version": "1.1.1"}


@app.get("/login")
def login_page(request: Request):
    if A.has_session(request):
        return RedirectResponse("/", status_code=302)
    return HTMLResponse(_render_login_html(), headers={"Cache-Control": "no-store"})


@app.post("/api/auth/login")
async def api_login(request: Request):
    A.verify_csrf(request)
    body = await request.json()
    if not A.verify_local_password(A.client_ip(request), str(body.get("username", "")), str(body.get("password", ""))):
        raise HTTPException(401, "用户名或密码错误")
    return A.issue_session(request)


@app.post("/api/auth/logout")
def api_logout(request: Request):
    A.verify_csrf(request)
    return A.clear_session(request)


@app.get("/")
@app.get("/ui")
@app.get("/ui/")
def index_page(request: Request):
    if not A.has_session(request):
        return RedirectResponse("/login", status_code=302)
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


# ===================== NODE WEBSOCKET =====================

@app.websocket("/api/node/ws")
async def node_ws_endpoint(ws: WebSocket):
    auth_hdr = ws.headers.get("authorization", "")
    bearer = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
    await ws.accept()
    try:
        hello = json.loads(await ws.receive_text())
        if hello.get("type") != "hello":
            await ws.close(code=1008)
            return
        if not A.verify_node_token(bearer or str(hello.get("token", ""))):
            await ws.send_text(json.dumps({"type": "error", "error": "Unauthorized node token"}))
            await ws.close(code=1008)
            return
        node = await N.NODES.register(ws, hello)
        await N.NODES.handle_node_loop(node)
    except WebSocketDisconnect:
        pass
    except Exception:
        try:
            await ws.close()
        except Exception:
            pass


# ===================== ADMIN CONTROL PLANE =====================

@app.get("/api/admin/overview", dependencies=[Depends(A.require_admin)])
def admin_overview():
    day_ago = time.time() - 86400
    with S.rdb() as c:
        stats_row = c.execute(
            """
            SELECT COUNT(*) AS reqs, COALESCE(AVG(latency_ms), 0) AS avg_lat,
                   COALESCE(SUM(cache_hit), 0) AS hits, COALESCE(SUM(chars_in), 0) AS chars_in,
                   COALESCE(SUM(tokens_out), 0) AS tokens_out
            FROM request_logs WHERE ts >= ?
            """,
            (day_ago,),
        ).fetchone()
        cache_count = c.execute("SELECT COUNT(*) FROM translation_cache").fetchone()[0]
        queue_counts = dict(c.execute("SELECT status, COUNT(*) FROM async_jobs GROUP BY status").fetchall())
        recent_logs = [
            dict(r)
            for r in c.execute(
                "SELECT ts, endpoint, backend, status_code, latency_ms, chars_in, tokens_out, cache_hit "
                "FROM request_logs ORDER BY id DESC LIMIT 30"
            ).fetchall()
        ]
    reqs = int(stats_row["reqs"] or 0)
    hits = int(stats_row["hits"] or 0)
    return {
        "app_title": C.APP_TITLE,
        "version": "1.1.1",
        "nodes": N.NODES.list_nodes_view(),
        "fallback": FB.FALLBACK.status(),
        "settings": S.get_settings(),
        "stats_24h": {
            "requests": reqs,
            "avg_latency_ms": round(float(stats_row["avg_lat"] or 0), 1),
            "cache_hits": hits,
            "cache_hit_rate": round((hits / reqs * 100.0), 1) if reqs else 0.0,
            "chars_in": int(stats_row["chars_in"] or 0),
            "tokens_out": int(stats_row["tokens_out"] or 0),
            "cache_entries": cache_count,
        },
        "queue_summary": queue_counts,
        "recent_logs": recent_logs,
    }


@app.post("/api/admin/node-token/reveal", dependencies=[Depends(A.require_admin)])
def admin_reveal_node_token():
    return {"ok": True, "node_token": S.load_cluster_secrets().get("node_token", "")}


@app.post("/api/admin/nodes/{node_id}/control", dependencies=[Depends(A.require_admin)])
async def admin_node_control(node_id: str, request: Request):
    body = await request.json()
    try:
        return await N.NODES.control_node(node_id, str(body.get("action", "")), body.get("params") or {})
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/admin/fallback/control", dependencies=[Depends(A.require_admin)])
async def admin_fallback_control(request: Request):
    action = str((await request.json()).get("action", ""))
    if action == "wake":
        await FB.FALLBACK.ensure_started()
    elif action == "unload":
        await FB.FALLBACK.unload()
    else:
        raise HTTPException(400, "未知操作")
    return {"ok": True, "fallback": FB.FALLBACK.status()}


@app.put("/api/admin/settings", dependencies=[Depends(A.require_admin)])
async def admin_update_settings(request: Request):
    return {"ok": True, "settings": S.update_settings(await request.json())}


@app.post("/api/admin/cache/clear", dependencies=[Depends(A.require_admin)])
def admin_clear_cache():
    with S.db() as c:
        deleted = c.execute("DELETE FROM translation_cache").rowcount
    return {"ok": True, "deleted": deleted}


@app.get("/api/admin/keys", dependencies=[Depends(A.require_admin)])
def admin_list_keys():
    with S.rdb() as c:
        rows = c.execute(
            """
            SELECT id, name, key_preview, enabled, rpm_limit,
                   total_requests, total_chars, total_tokens, created_at, last_used_at
            FROM api_keys ORDER BY created_at ASC
            """
        ).fetchall()
    return {"keys": [dict(r) for r in rows]}


@app.post("/api/admin/keys", dependencies=[Depends(A.require_admin)])
async def admin_create_key(request: Request):
    body = await request.json()
    name = str(body.get("name") or "新建密钥").strip()[:64]
    rpm = max(10, min(5000, int(body.get("rpm_limit") or 240)))
    raw_key = "sk-mt-" + secrets.token_urlsafe(24)
    kid = "key_" + secrets.token_hex(6)
    with S.db() as c:
        c.execute(
            """
            INSERT INTO api_keys(id, name, key_hash, key_preview, raw_key, enabled, rpm_limit, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (kid, name, S.key_hash(raw_key), S.mask_key(raw_key), raw_key, rpm, time.time()),
        )
    return {"ok": True, "id": kid, "name": name, "key": raw_key, "key_preview": S.mask_key(raw_key)}


@app.post("/api/admin/keys/{key_id}/reveal", dependencies=[Depends(A.require_admin)])
def admin_reveal_key(key_id: str):
    with S.rdb() as c:
        row = c.execute("SELECT raw_key FROM api_keys WHERE id=?", (key_id,)).fetchone()
    if not row or not row["raw_key"]:
        raise HTTPException(404, "该密钥不支持明文查看")
    return {"ok": True, "key": row["raw_key"]}


@app.patch("/api/admin/keys/{key_id}", dependencies=[Depends(A.require_admin)])
async def admin_patch_key(key_id: str, request: Request):
    body = await request.json()
    with S.db() as c:
        if "enabled" in body:
            c.execute("UPDATE api_keys SET enabled=? WHERE id=?", (1 if body["enabled"] else 0, key_id))
        if "rpm_limit" in body:
            c.execute("UPDATE api_keys SET rpm_limit=? WHERE id=?", (max(10, int(body["rpm_limit"])), key_id))
        if "name" in body:
            c.execute("UPDATE api_keys SET name=? WHERE id=?", (str(body["name"]).strip()[:64], key_id))
    return {"ok": True}


@app.delete("/api/admin/keys/{key_id}", dependencies=[Depends(A.require_admin)])
def admin_delete_key(key_id: str):
    if key_id == "key_primary":
        raise HTTPException(400, "默认主密钥不可删除，可禁用或新建其他密钥")
    with S.db() as c:
        c.execute("DELETE FROM api_keys WHERE id=?", (key_id,))
    return {"ok": True}


# ===================== SHARED HELPERS =====================

def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in content)
    return str(content or "")


async def _translate_batch(
    texts: list[str], source_lang: str, target_lang: str, mode: str, endpoint_name: str, key_info: dict
) -> tuple[list[str], str]:
    settings = S.get_settings()
    use_cache = bool(settings.get("cache_enabled", True))
    results, backends = [], set()
    total_chars, total_tokens = 0, 0
    t0 = time.perf_counter()

    for txt in texts:
        if not txt or not txt.strip():
            results.append(txt)
            continue
        total_chars += len(txt)
        cached = S.lookup_cache(mode, source_lang, target_lang, txt) if use_cache else None
        if cached:
            results.append(cached["text"])
            backends.add(f"cache({cached['backend']})")
            S.log_request(endpoint_name, cached["backend"], 200, (time.perf_counter() - t0) * 1000, len(txt), 0, True)
            continue
        msgs = P.build_translation_messages(txt, source_lang, target_lang, mode, settings)
        res = await N.NODES.complete_chat(
            msgs,
            temperature=0.1,
            max_tokens=max(256, min(2048, len(txt) * 2)),
            allow_cpu_fallback=True,
            fallback_raw_text=txt,
            fallback_target_lang=target_lang,
        )
        results.append(res["text"])
        backends.add(res["backend"])
        tok_out = int(res.get("usage", {}).get("completion_tokens", max(1, len(res["text"]) // 2)))
        total_tokens += tok_out
        if use_cache and not res.get("fallback"):
            S.store_cache(mode, source_lang, target_lang, txt, res["text"], res["backend"])
        S.log_request(endpoint_name, res["backend"], 200, (time.perf_counter() - t0) * 1000, len(txt), tok_out, False)

    A.record_key_usage(key_info["id"], total_chars, total_tokens)
    return results, ",".join(sorted(backends)) or "none"


async def _stream_or_fallback(
    adapted: list[dict], fallback_text: str | None, temperature: float, max_tokens: int, endpoint: str, key_info: dict, chars_in: int
):
    """Unified streaming event source: waits for a GPU slot, streams from GPU, or falls back safely if no GPU is available."""
    settings = S.get_settings()
    timeout_sec = float(settings.get("cold_start_timeout_sec", 90)) + 15.0
    t0 = time.perf_counter()
    node = await N.NODES.acquire_candidate(wait_timeout_sec=15.0)

    if node is not None:
        out_len = 0
        try:
            yield {"kind": "start", "backend": node.node_id}
            async for ev in N.NODES.stream_chat_on_node(
                node,
                adapted,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout_sec=timeout_sec,
                slot_acquired=True,
            ):
                if ev["type"] == "delta":
                    out_len += len(ev["delta"])
                    yield {"kind": "delta", "delta": ev["delta"], "backend": node.node_id}
                elif ev["type"] == "done":
                    tok_out = int(ev.get("usage", {}).get("completion_tokens") or max(1, out_len // 2))
                    A.record_key_usage(key_info["id"], chars_in, tok_out)
                    S.log_request(endpoint, node.node_id, 200, (time.perf_counter() - t0) * 1000, chars_in, tok_out, False)
                    yield {"kind": "done", "backend": node.node_id, "tokens_out": tok_out}
                    return
        except Exception:
            if out_len > 0:
                raise
        finally:
            await N.NODES.release_candidate(node)

    res = await N.NODES.complete_chat(
        adapted,
        temperature=temperature,
        max_tokens=max_tokens,
        allow_cpu_fallback=fallback_text is not None,
        fallback_raw_text=fallback_text,
    )
    tok_out = int(res["usage"].get("completion_tokens", max(1, len(res["text"]) // 2)))
    A.record_key_usage(key_info["id"], chars_in, tok_out)
    S.log_request(endpoint, res["backend"], 200, (time.perf_counter() - t0) * 1000, chars_in, tok_out, False)
    yield {"kind": "start", "backend": res["backend"]}
    yield {"kind": "delta", "delta": res["text"], "backend": res["backend"]}
    yield {"kind": "done", "backend": res["backend"], "tokens_out": tok_out}


# ===================== OPENAI & ANTHROPIC APIs =====================

@app.get("/v1/models")
def openai_models(request: Request):
    A.require_api_key(request)
    created = 1730000000
    return {
        "object": "list",
        "data": [
            {"id": "hy-mt2-1.8b", "object": "model", "created": created, "owned_by": "tencent-hunyuan"},
            {"id": "hy-mt2-dev", "object": "model", "created": created, "owned_by": "hymt-translate-hub"},
            {"id": "hy-mt2-general", "object": "model", "created": created, "owned_by": "hymt-translate-hub"},
        ],
    }


@app.post("/v1/chat/completions")
async def openai_chat_completions(request: Request):
    key_info = A.require_api_key(request)
    body = await request.json()
    settings = S.get_settings()
    model = str(body.get("model") or "hy-mt2-1.8b")
    if not settings.get("allow_model_alias", True) and model.lower() not in {"hy-mt2-1.8b", "hy-mt2-dev", "hy-mt2-general", "hy-mt2"}:
        raise HTTPException(400, {"error": {"message": f"Unknown model: {model}", "type": "invalid_request_error"}})

    raw_msgs = body.get("messages") or []
    if not isinstance(raw_msgs, list) or not raw_msgs:
        raise HTTPException(400, {"error": {"message": "messages array is required", "type": "invalid_request_error"}})

    norm_msgs = [{"role": str(m.get("role", "user")), "content": _extract_text(m.get("content", ""))} for m in raw_msgs]
    adapted = P.adapt_chat_messages(norm_msgs, model, settings)
    fb_text = P.extract_nmt_fallback_text(norm_msgs, settings)
    temperature = float(body.get("temperature", 0.1))
    max_tokens = max(16, min(4096, int(body.get("max_tokens") or body.get("max_completion_tokens") or 1024)))
    chars_in = sum(len(m["content"]) for m in norm_msgs)
    chat_id = "chatcmpl-" + secrets.token_hex(12)
    created_ts = int(time.time())
    t0 = time.perf_counter()

    if not body.get("stream", False):
        try:
            res = await N.NODES.complete_chat(
                adapted,
                temperature=temperature,
                max_tokens=max_tokens,
                allow_cpu_fallback=fb_text is not None,
                fallback_raw_text=fb_text,
            )
        except Exception as exc:
            S.log_request("/v1/chat/completions", "error", 503, (time.perf_counter() - t0) * 1000, chars_in, 0, False)
            raise HTTPException(503, {"error": {"message": str(exc), "type": "server_error"}}) from exc

        usage = res["usage"]
        A.record_key_usage(key_info["id"], chars_in, int(usage.get("completion_tokens", 0)))
        S.log_request("/v1/chat/completions", res["backend"], 200, (time.perf_counter() - t0) * 1000, chars_in, int(usage.get("completion_tokens", 0)), False)
        return JSONResponse(
            {
                "id": chat_id,
                "object": "chat.completion",
                "created": created_ts,
                "model": model,
                "system_fingerprint": res["backend"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": res["text"]}, "finish_reason": "stop"}],
                "usage": usage,
            },
            headers={"X-Translation-Backend": res["backend"]},
        )

    async def sse_gen():
        try:
            async for ev in _stream_or_fallback(adapted, fb_text, temperature, max_tokens, "/v1/chat/completions", key_info, chars_in):
                if ev["kind"] == "start":
                    chunk = {"id": chat_id, "object": "chat.completion.chunk", "created": created_ts, "model": model, "system_fingerprint": ev["backend"], "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]}
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                elif ev["kind"] == "delta":
                    chunk = {"id": chat_id, "object": "chat.completion.chunk", "created": created_ts, "model": model, "system_fingerprint": ev["backend"], "choices": [{"index": 0, "delta": {"content": ev["delta"]}, "finish_reason": None}]}
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                elif ev["kind"] == "done":
                    chunk = {"id": chat_id, "object": "chat.completion.chunk", "created": created_ts, "model": model, "system_fingerprint": ev["backend"], "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
        except Exception as exc:
            yield f"data: {json.dumps({'error': {'message': str(exc), 'type': 'server_error'}}, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

    return StreamingResponse(sse_gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.post("/v1/messages")
async def anthropic_messages(request: Request):
    key_info = A.require_api_key(request)
    body = await request.json()
    settings = S.get_settings()
    model = str(body.get("model") or "hy-mt2-1.8b")
    max_tokens = max(16, min(4096, int(body.get("max_tokens") or 1024)))
    temperature = float(body.get("temperature", 0.1))

    norm_msgs: list[dict] = []
    if body.get("system"):
        norm_msgs.append({"role": "system", "content": _extract_text(body["system"])})
    for m in body.get("messages") or []:
        norm_msgs.append({"role": str(m.get("role", "user")), "content": _extract_text(m.get("content", ""))})
    if not norm_msgs:
        raise HTTPException(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "messages required"}})

    adapted = P.adapt_chat_messages(norm_msgs, model, settings)
    fb_text = P.extract_nmt_fallback_text(norm_msgs, settings)
    chars_in = sum(len(m["content"]) for m in norm_msgs)
    msg_id = "msg_" + secrets.token_hex(12)
    t0 = time.perf_counter()

    if not body.get("stream", False):
        try:
            res = await N.NODES.complete_chat(
                adapted,
                temperature=temperature,
                max_tokens=max_tokens,
                allow_cpu_fallback=fb_text is not None,
                fallback_raw_text=fb_text,
            )
        except Exception as exc:
            raise HTTPException(503, {"type": "error", "error": {"type": "overloaded_error", "message": str(exc)}}) from exc

        usage = res["usage"]
        A.record_key_usage(key_info["id"], chars_in, int(usage.get("completion_tokens", 0)))
        S.log_request("/v1/messages", res["backend"], 200, (time.perf_counter() - t0) * 1000, chars_in, int(usage.get("completion_tokens", 0)), False)
        return JSONResponse(
            {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": res["text"]}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": int(usage.get("prompt_tokens", 0)), "output_tokens": int(usage.get("completion_tokens", 0))},
            },
            headers={"X-Translation-Backend": res["backend"]},
        )

    async def anthropic_sse():
        yield f"event: message_start\ndata: {json.dumps({'type': 'message_start', 'message': {'id': msg_id, 'type': 'message', 'role': 'assistant', 'model': model, 'content': [], 'stop_reason': None, 'usage': {'input_tokens': max(1, chars_in // 4), 'output_tokens': 0}}})}\n\n"
        yield f"event: content_block_start\ndata: {json.dumps({'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}})}\n\n"
        out_tokens = 0
        async for ev in _stream_or_fallback(adapted, fb_text, temperature, max_tokens, "/v1/messages", key_info, chars_in):
            if ev["kind"] == "delta":
                yield f"event: content_block_delta\ndata: {json.dumps({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': ev['delta']}}, ensure_ascii=False)}\n\n"
            elif ev["kind"] == "done":
                out_tokens = ev["tokens_out"]
        yield f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': 0})}\n\n"
        yield f"event: message_delta\ndata: {json.dumps({'type': 'message_delta', 'delta': {'stop_reason': 'end_turn', 'stop_sequence': None}, 'usage': {'output_tokens': out_tokens}})}\n\n"
        yield f"event: message_stop\ndata: {json.dumps({'type': 'message_stop'})}\n\n"

    return StreamingResponse(anthropic_sse(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# ===================== TRANSLATION PLUGIN ENDPOINTS =====================

@app.get("/languages")
def list_languages():
    langs = ["zh", "zh-tw", "en", "ja", "ko", "fr", "de", "es", "ru"]
    return {src: [t for t in langs if t != src] for src in langs}


@app.post("/translate")
@app.post("/kiss")
async def translate_endpoint(request: Request):
    body = await request.json()
    key_info = A.require_api_key(request, body_key=body.get("token") or body.get("api_key"))
    settings = S.get_settings()
    src_lang = P.normalize_lang(body.get("from") or body.get("source_lang") or "auto", "auto")
    tgt_lang = P.normalize_lang(body.get("to") or body.get("target_lang") or "zh", "zh")
    mode = str(body.get("mode") or settings.get("default_mode", "dev"))
    raw_text = body.get("text") if "text" in body else body.get("texts")
    is_batch = isinstance(raw_text, list)
    texts = [str(x) for x in raw_text] if is_batch else [str(raw_text or "")]

    try:
        outputs, backend = await _translate_batch(texts, src_lang, tgt_lang, mode, "/translate", key_info)
    except Exception as exc:
        raise HTTPException(503, {"error": str(exc)}) from exc

    payload = (
        {"results": outputs, "text": outputs, "from": src_lang, "to": tgt_lang, "backend": backend}
        if is_batch
        else {"result": outputs[0], "text": outputs[0], "from": src_lang, "to": tgt_lang, "backend": backend}
    )
    return JSONResponse(payload, headers={"X-Translation-Backend": backend})


@app.post("/imme")
async def immersive_translate_endpoint(request: Request):
    body = await request.json()
    key_info = A.require_api_key(request, body_key=body.get("token"))
    settings = S.get_settings()
    src_lang = P.normalize_lang(body.get("source_lang") or "auto", "auto")
    tgt_lang = P.normalize_lang(body.get("target_lang") or "zh", "zh")
    mode = str(body.get("mode") or settings.get("default_mode", "dev"))
    text_list = [str(x) for x in (body.get("text_list") or [])]

    try:
        outputs, backend = await _translate_batch(text_list, src_lang, tgt_lang, mode, "/imme", key_info)
    except Exception as exc:
        raise HTTPException(503, {"error": str(exc)}) from exc

    detected = "en" if src_lang == "auto" else src_lang
    return JSONResponse(
        {"translations": [{"detected_source_lang": detected, "text": t} for t in outputs]},
        headers={"X-Translation-Backend": backend},
    )


@app.post("/deeplx")
@app.post("/v2/translate")
async def deeplx_endpoint(request: Request):
    body = await request.json()
    key_info = A.require_api_key(request, body_key=body.get("auth_key"))
    settings = S.get_settings()
    src_lang = P.normalize_lang(body.get("source_lang") or "auto", "auto")
    tgt_lang = P.normalize_lang(body.get("target_lang") or "zh", "zh")
    mode = str(body.get("mode") or settings.get("default_mode", "dev"))
    raw = body.get("text")
    is_list = isinstance(raw, list)
    texts = [str(x) for x in raw] if is_list else [str(raw or "")]

    try:
        outputs, backend = await _translate_batch(texts, src_lang, tgt_lang, mode, str(request.url.path), key_info)
    except Exception as exc:
        raise HTTPException(503, {"code": 503, "message": str(exc)}) from exc

    if request.url.path.endswith("/v2/translate") or is_list:
        return JSONResponse(
            {"translations": [{"detected_source_language": src_lang.upper(), "text": t} for t in outputs]},
            headers={"X-Translation-Backend": backend},
        )
    return JSONResponse(
        {"code": 200, "id": int(time.time() * 1000), "data": outputs[0], "alternatives": [], "source_lang": src_lang.upper(), "target_lang": tgt_lang.upper()},
        headers={"X-Translation-Backend": backend},
    )


# ===================== ASYNC JOB QUEUE API =====================

@app.post("/v1/async/translations", status_code=202)
async def create_async_translation(request: Request):
    key_info = A.require_api_key(request)
    body = await request.json()
    settings = S.get_settings()
    raw = body.get("texts") if "texts" in body else body.get("text")
    texts = [str(x) for x in raw] if isinstance(raw, list) else ([raw] if isinstance(raw, str) and raw.strip() else [])
    if not texts:
        raise HTTPException(400, "请提供 text 或 texts 数组")
    if len(texts) > 2000:
        raise HTTPException(400, "单次异步任务最多支持 2000 条文本")

    try:
        res = QW.JOBS.submit_job(
            texts=texts,
            source_lang=P.normalize_lang(body.get("source_lang") or body.get("from") or "auto", "auto"),
            target_lang=P.normalize_lang(body.get("target_lang") or body.get("to") or "zh", "zh"),
            mode=str(body.get("mode") or settings.get("default_mode", "dev")),
            allow_fallback=bool(body.get("allow_fallback", False)),
            webhook_url=body.get("webhook_url"),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    A.record_key_usage(key_info["id"], sum(len(t) for t in texts), 0)
    return res


@app.get("/v1/async/jobs")
def list_async_jobs(request: Request, limit: int = 30):
    A.require_api_key(request)
    with S.rdb() as c:
        rows = c.execute(
            """
            SELECT job_id, status, mode, source_lang, target_lang, allow_fallback,
                   total_items, completed_items, backend_used, error, created_at, started_at, finished_at
            FROM async_jobs ORDER BY created_at DESC LIMIT ?
            """,
            (max(1, min(100, limit)),),
        ).fetchall()
    return {"jobs": [dict(r) for r in rows]}


@app.get("/v1/async/jobs/{job_id}")
def get_async_job(job_id: str, request: Request):
    A.require_api_key(request)
    with S.rdb() as c:
        row = c.execute("SELECT * FROM async_jobs WHERE job_id=?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(404, "异步任务不存在")
    d = dict(row)
    d["inputs"] = json.loads(d.pop("input_json", "[]"))
    d["translations"] = json.loads(d.pop("output_json") or "null")
    return d


@app.delete("/v1/async/jobs/{job_id}")
def cancel_async_job(job_id: str, request: Request):
    A.require_api_key(request)
    with S.db() as c:
        updated = c.execute(
            "UPDATE async_jobs SET status='cancelled', finished_at=? WHERE job_id=? AND status IN ('queued', 'running')",
            (time.time(), job_id),
        ).rowcount
    if not updated:
        raise HTTPException(400, "任务已完成或不存在，无法取消")
    return {"ok": True, "job_id": job_id, "status": "cancelled"}

"""Persistent SQLite async translation job worker with GPU-wait scheduling & SSRF-safe webhooks."""
import asyncio
import ipaddress
import json
import secrets
import socket
import time
from urllib.parse import urlsplit

import httpx

from . import nodes as N
from . import prompts as P
from . import store as S


def validate_webhook_url(url: str | None) -> str | None:
    if not url or not url.strip():
        return None
    url = url.strip()
    parsed = urlsplit(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Webhook URL 必须为合法的 http/https 地址且不含认证信息")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError(f"Webhook 域名无法解析: {parsed.hostname}") from exc
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            raise ValueError("安全策略禁止 Webhook 指向回环或链路本地地址")
    return url


class AsyncJobProcessor:
    def __init__(self):
        self._task: asyncio.Task | None = None
        self._wake_event = asyncio.Event()

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop())

    def submit_job(
        self,
        texts: list[str],
        source_lang: str = "auto",
        target_lang: str = "zh",
        mode: str = "dev",
        allow_fallback: bool = False,
        webhook_url: str | None = None,
    ) -> dict:
        validated_hook = validate_webhook_url(webhook_url)
        job_id = "job_" + secrets.token_hex(10)
        with S.db() as c:
            c.execute(
                """
                INSERT INTO async_jobs
                (job_id, status, mode, source_lang, target_lang, allow_fallback, webhook_url,
                 total_items, completed_items, input_json, created_at)
                VALUES (?, 'queued', ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    job_id,
                    mode,
                    source_lang,
                    target_lang,
                    1 if allow_fallback else 0,
                    validated_hook,
                    len(texts),
                    json.dumps(texts, ensure_ascii=False),
                    time.time(),
                ),
            )
        self._wake_event.set()
        return {"job_id": job_id, "status": "queued", "total_items": len(texts), "poll_url": f"/v1/async/jobs/{job_id}"}

    async def _run_loop(self) -> None:
        while True:
            try:
                with S.rdb() as c:
                    row = c.execute("SELECT * FROM async_jobs WHERE status='queued' ORDER BY created_at ASC LIMIT 1").fetchone()
                if not row:
                    self._wake_event.clear()
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=4.0)
                    except asyncio.TimeoutError:
                        pass
                    continue
                job = dict(row)
                if not N.NODES.has_gpu_capacity() and not bool(job["allow_fallback"]):
                    await asyncio.sleep(3.0)
                    continue
                await self._process_job(job)
            except Exception:
                await asyncio.sleep(2.0)

    def _is_cancelled(self, job_id: str) -> bool:
        with S.rdb() as c:
            st = c.execute("SELECT status FROM async_jobs WHERE job_id=?", (job_id,)).fetchone()
            return not st or st["status"] == "cancelled"

    async def _process_job(self, job: dict) -> None:
        job_id = job["job_id"]
        with S.db() as c:
            if not c.execute("UPDATE async_jobs SET status='running', started_at=? WHERE job_id=? AND status='queued'", (time.time(), job_id)).rowcount:
                return

        texts: list[str] = json.loads(job["input_json"])
        mode, src_lang, tgt_lang = job["mode"], job["source_lang"], job["target_lang"]
        allow_fb = bool(job["allow_fallback"])
        settings = S.get_settings()
        use_cache = bool(settings.get("cache_enabled", True))
        outputs: list[str] = []
        backends: set[str] = set()

        try:
            for idx, text in enumerate(texts):
                if self._is_cancelled(job_id):
                    return
                if not text or not text.strip():
                    outputs.append(text)
                else:
                    cached = S.lookup_cache(mode, src_lang, tgt_lang, text) if use_cache else None
                    if cached:
                        outputs.append(cached["text"])
                        backends.add(f"cache({cached['backend']})")
                    else:
                        while not N.NODES.has_gpu_capacity() and not allow_fb:
                            await asyncio.sleep(3.0)
                            if self._is_cancelled(job_id):
                                return
                        msgs = P.build_translation_messages(text, src_lang, tgt_lang, mode, settings)
                        res = await N.NODES.complete_chat(
                            msgs,
                            temperature=0.1,
                            max_tokens=max(256, min(2048, len(text) * 2)),
                            allow_cpu_fallback=allow_fb,
                            fallback_raw_text=text,
                            fallback_target_lang=tgt_lang,
                        )
                        outputs.append(res["text"])
                        backends.add(res["backend"])
                        if use_cache and not res.get("fallback"):
                            S.store_cache(mode, src_lang, tgt_lang, text, res["text"], res["backend"])
                with S.db() as c:
                    c.execute(
                        "UPDATE async_jobs SET completed_items=?, backend_used=? WHERE job_id=?",
                        (idx + 1, ",".join(sorted(backends)), job_id),
                    )

            backend_str = ",".join(sorted(backends)) or "none"
            with S.db() as c:
                c.execute(
                    """
                    UPDATE async_jobs
                    SET status='completed', completed_items=?, backend_used=?, output_json=?, finished_at=?
                    WHERE job_id=? AND status!='cancelled'
                    """,
                    (len(outputs), backend_str, json.dumps(outputs, ensure_ascii=False), time.time(), job_id),
                )
            if job.get("webhook_url"):
                try:
                    validate_webhook_url(job["webhook_url"])
                    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False, trust_env=False) as client:
                        await client.post(
                            job["webhook_url"],
                            json={"job_id": job_id, "status": "completed", "backend_used": backend_str, "total_items": len(outputs), "translations": outputs},
                        )
                except Exception:
                    pass
        except Exception as exc:
            with S.db() as c:
                c.execute("UPDATE async_jobs SET status='failed', error=?, finished_at=? WHERE job_id=?", (str(exc)[:500], time.time(), job_id))


JOBS = AsyncJobProcessor()

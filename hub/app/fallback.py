"""Lazy-loaded LinguaSpark CPU fallback supervisor running locally inside the Hub container."""
import asyncio
import os
from pathlib import Path
import time

import httpx

from . import config as C
from . import prompts as P
from . import store as S


class LinguaSparkFallback:
    def __init__(self):
        self.proc: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Lock()
        self.last_used_at: float = 0.0
        self.total_requests: int = 0
        self._watchdog_task: asyncio.Task | None = None

    def _active_models_dir(self) -> Path | None:
        for d in (C.LINGUASPARK_MODELS_DIR, C.DATA_DIR / "models"):
            if d.exists() and any(p.is_dir() and not p.name.startswith(".") for p in d.iterdir()):
                return d
        return None

    def available(self) -> bool:
        return C.LINGUASPARK_BIN.exists() and self._active_models_dir() is not None

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def status(self) -> dict:
        settings = S.get_settings()
        idle_sec = round(time.time() - self.last_used_at, 1) if self.is_running() and self.last_used_at else 0.0
        return {
            "enabled": bool(settings.get("cpu_fallback_enabled", True)),
            "available": self.available(),
            "state": "hot" if self.is_running() else "cold",
            "idle_seconds": idle_sec,
            "idle_unload_sec": int(settings.get("cpu_fallback_idle_sec", 300)),
            "total_requests": self.total_requests,
            "engine": "LinguaSpark (Rust NMT en->zh)",
        }

    async def start_watchdog(self) -> None:
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._idle_loop())

    async def _idle_loop(self) -> None:
        while True:
            await asyncio.sleep(15)
            try:
                if not self.is_running():
                    continue
                idle_limit = int(S.get_settings().get("cpu_fallback_idle_sec", 300))
                if idle_limit > 0 and self.last_used_at and (time.time() - self.last_used_at) > idle_limit:
                    await self.unload()
            except Exception:
                pass

    async def ensure_started(self) -> None:
        models_dir = self._active_models_dir()
        if not C.LINGUASPARK_BIN.exists() or models_dir is None:
            raise RuntimeError("内置 LinguaSpark CPU 兜底引擎未安装模型文件")
        async with self.lock:
            if self.is_running():
                self.last_used_at = time.time()
                return
            env = {
                **os.environ,
                "IP": "127.0.0.1",
                "PORT": str(C.LINGUASPARK_PORT),
                "MODELS_DIR": str(models_dir),
                "NUM_WORKERS": "2",
                "RUST_LOG": "warn",
            }
            self.proc = await asyncio.create_subprocess_exec(
                str(C.LINGUASPARK_BIN),
                env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self.last_used_at = time.time()
            url = f"http://127.0.0.1:{C.LINGUASPARK_PORT}/languages"
            async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                for _ in range(40):
                    if self.proc.returncode is not None:
                        raise RuntimeError(f"LinguaSpark 进程异常退出: {self.proc.returncode}")
                    try:
                        if (await client.get(url)).status_code == 200:
                            return
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.2)
            await self.unload()
            raise RuntimeError("LinguaSpark CPU 兜底引擎启动超时")

    async def unload(self) -> None:
        async with self.lock:
            if self.proc and self.proc.returncode is None:
                self.proc.terminate()
                try:
                    await asyncio.wait_for(self.proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    self.proc.kill()
            self.proc = None

    async def translate_texts(self, texts: list[str], source_lang: str = "en", target_lang: str = "zh") -> list[str]:
        tgt = P.normalize_lang(target_lang, "zh")
        if tgt not in ("zh", "zh-cn", "zh-hans"):
            raise RuntimeError(f"内置 CPU 兜底仅支持英译中 (en->zh)，当前目标语种为 {tgt}")
        await self.ensure_started()

        masked_list, tokens_list = [], []
        for t in texts:
            if P.is_primarily_chinese(t):
                masked_list.append("")
                tokens_list.append((t, True))
            else:
                m, toks = P.protect_code_spans(t)
                masked_list.append(m)
                tokens_list.append((toks, False))

        to_translate = [m for m, (_, skip) in zip(masked_list, tokens_list) if not skip]
        translated_subset: list[str] = []
        if to_translate:
            async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
                r = await client.post(
                    f"http://127.0.0.1:{C.LINGUASPARK_PORT}/translate",
                    json={"text": to_translate, "from": "en", "to": "zh"},
                )
                if r.status_code != 200:
                    raise RuntimeError(f"LinguaSpark 返回错误 ({r.status_code})")
                raw_out = r.json().get("text")
                translated_subset = raw_out if isinstance(raw_out, list) else [str(raw_out)]

        self.last_used_at = time.time()
        self.total_requests += len(texts)
        it = iter(translated_subset)
        return [meta if skip else P.restore_code_spans(next(it, ""), meta) for meta, skip in tokens_list]


FALLBACK = LinguaSparkFallback()

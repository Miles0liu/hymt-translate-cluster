"""Cross-platform GPU Translation Worker Core (macOS Metal & Windows CUDA/Vulkan).

Features:
- Outbound WebSocket connection to Hub with fast URL failover (LAN -> Tailscale -> Public TLS).
- On-demand cold start (0 MB VRAM standby) + configurable idle auto-unload.
- Unified, live-configurable backoff policy (battery, RAM, VRAM, external GPU/CPU util with hysteresis).
- Optional first-run auto-bootstrap of llama-server & Hy-MT2-1.8B GGUF.
"""
import asyncio
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Callable

import httpx
import psutil
import websockets

import bootstrap as BS

IS_MAC = BS.IS_MAC
IS_WIN = BS.IS_WIN
NO_WINDOW = BS.NO_WINDOW

DEFAULT_BACKOFF_POLICY = {
    "enabled": True,
    "allow_on_battery": not IS_MAC,
    "min_free_ram_mb": 2400,
    "min_free_vram_mb": 2200,
    "max_gpu_util_pct": 80,
    "max_cpu_util_pct": 85,
    "trigger_seconds": 9,
    "recover_seconds": 15,
    "unload_on_backoff": True,
}


def merge_backoff_policy(raw: dict | None, base: dict | None = None) -> dict:
    p = dict(DEFAULT_BACKOFF_POLICY if base is None else base)
    if not isinstance(raw, dict):
        return p
    for bkey in ("enabled", "allow_on_battery", "unload_on_backoff"):
        if bkey in raw:
            p[bkey] = bool(raw[bkey])
    for ikey, lo, hi in (
        ("min_free_ram_mb", 512, 65536),
        ("min_free_vram_mb", 512, 65536),
        ("max_gpu_util_pct", 20, 100),
        ("max_cpu_util_pct", 20, 100),
        ("trigger_seconds", 3, 120),
        ("recover_seconds", 3, 300),
    ):
        if ikey in raw and raw[ikey] is not None:
            try:
                p[ikey] = max(lo, min(hi, int(raw[ikey])))
            except (TypeError, ValueError):
                pass
    return p


def _run_quiet(cmd: list[str], timeout: float = 3.0) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW)
        return r.stdout or ""
    except Exception:
        return ""


class SystemProbe:
    """Platform-native GPU, VRAM, RAM, CPU, and Battery sensor with cached psutil handles."""

    def __init__(self):
        psutil.cpu_percent(None)
        self._proc_cache: tuple[int, psutil.Process] | None = None

    def _engine_metrics(self, pid: int | None) -> tuple[float, float]:
        if not pid:
            self._proc_cache = None
            return 0.0, 0.0
        try:
            if not self._proc_cache or self._proc_cache[0] != pid:
                p = psutil.Process(pid)
                p.cpu_percent(None)
                self._proc_cache = (pid, p)
            proc = self._proc_cache[1]
            rss_mb = proc.memory_info().rss / (1024 * 1024)
            cpu_pct = proc.cpu_percent(None) / max(1, psutil.cpu_count() or 1)
            return round(rss_mb, 1), round(cpu_pct, 1)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            self._proc_cache = None
            return 0.0, 0.0

    def sample(self, engine_pid: int | None) -> dict:
        vm = psutil.virtual_memory()
        total_cpu = psutil.cpu_percent(None)
        eng_rss_mb, eng_cpu_pct = self._engine_metrics(engine_pid)
        data = {
            "cpu_percent": round(total_cpu, 1),
            "ext_cpu_percent": round(max(0.0, total_cpu - eng_cpu_pct), 1),
            "ram_total_mb": round(vm.total / (1024 * 1024), 1),
            "ram_used_mb": round((vm.total - vm.available) / (1024 * 1024), 1),
            "ram_free_mb": round(vm.available / (1024 * 1024), 1),
            "engine_rss_mb": eng_rss_mb,
            "gpu_util_percent": 0.0,
            "vram_total_mb": 0.0,
            "vram_used_mb": 0.0,
            "vram_free_mb": 0.0,
            "has_battery": False,
            "on_battery": False,
            "battery_percent": 100,
            "vm_pressure_level": 1,
        }

        if IS_MAC:
            batt = _run_quiet(["pmset", "-g", "batt"], timeout=2.0)
            if any(k in batt for k in ("InternalBattery", "Battery Power", "AC Power")):
                data["has_battery"] = True
                data["on_battery"] = "Battery Power" in batt
                m = re.search(r"(\d+)%", batt)
                if m:
                    data["battery_percent"] = int(m.group(1))
            press = _run_quiet(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], timeout=1.5).strip()
            if press.isdigit():
                data["vm_pressure_level"] = int(press)
            ioreg = _run_quiet(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"], timeout=2.0)
            if m_u := re.search(r'"Device Utilization %"\s*=\s*(\d+)', ioreg):
                data["gpu_util_percent"] = float(m_u.group(1))
            if m_m := re.search(r'"In use system memory"\s*=\s*(\d+)', ioreg):
                data["vram_total_mb"] = data["ram_total_mb"]
                data["vram_used_mb"] = round(max(int(m_m.group(1)) / (1024 * 1024), eng_rss_mb), 1)
                data["vram_free_mb"] = data["ram_free_mb"]
        elif IS_WIN:
            smi = _run_quiet(
                ["nvidia-smi", "--query-gpu=utilization.gpu,memory.total,memory.used,memory.free", "--format=csv,noheader,nounits"],
                timeout=3.0,
            ).strip()
            if smi:
                parts = [x.strip() for x in smi.splitlines()[0].split(",")]
                if len(parts) >= 4:
                    try:
                        data["gpu_util_percent"] = float(parts[0])
                        data["vram_total_mb"] = float(parts[1])
                        data["vram_used_mb"] = float(parts[2])
                        data["vram_free_mb"] = float(parts[3])
                    except ValueError:
                        pass
        return data


class WorkerNodeAgent:
    POLL_INTERVAL_SEC = 3.0

    def __init__(self, config_path: Path, on_state_change: Callable[[], None] | None = None):
        self.config_path = config_path
        self.cfg = json.loads(config_path.read_text("utf-8"))
        self.on_state_change = on_state_change

        det_plat, det_gpu, det_prio = BS.detect_platform_defaults()
        self.node_id: str = self.cfg["node_id"]
        self.name: str = self.cfg["name"]
        self.platform_tag: str = det_plat if self.cfg.get("platform") in (None, "", "auto") else str(self.cfg["platform"])
        self.gpu_name: str = det_gpu if self.cfg.get("gpu_name") in (None, "", "auto") else str(self.cfg["gpu_name"])
        self.default_priority: int = int(self.cfg.get("default_priority", det_prio))
        self.max_concurrency: int = max(1, int(self.cfg.get("max_concurrency", 4 if IS_WIN else 2)))
        self.ctx_per_slot: int = max(2048, int(self.cfg.get("ctx_per_slot", 4096)))
        self.hub_urls: list[str] = list(self.cfg["hub_ws_urls"])
        self.node_token: str = self.cfg["node_token"]
        self.web_admin_url: str = self.cfg.get("web_admin_url", "http://127.0.0.1:9189/")
        self.local_port: int = int(self.cfg.get("local_port", 18981))

        self.paused: bool = bool(self.cfg.get("paused", False))
        self.idle_unload_sec: int = int(self.cfg.get("idle_unload_sec", 600))
        init_bp = dict(self.cfg.get("backoff_policy") or {})
        if "allow_on_battery" not in init_bp and "allow_on_battery" in self.cfg:
            init_bp["allow_on_battery"] = bool(self.cfg["allow_on_battery"])
        self.backoff_policy: dict = merge_backoff_policy(init_bp)

        self.probe = SystemProbe()
        self.proc: subprocess.Popen | None = None
        self.engine_state: str = "cold"  # cold | warming | hot | backoff
        self.backoff_reasons: list[str] = []
        self.bootstrap_status: str = ""
        self.telemetry: dict = {}
        self.hub_connected: bool = False
        self.current_hub_url: str = ""
        self.active_requests: int = 0
        self.total_requests: int = 0
        self.last_tps: float = 0.0
        self.last_used_at: float = 0.0

        self._high_load_streak: int = 0
        self._calm_load_streak: int = 0
        self._load_backoff_active: bool = False

        self._loop: asyncio.AbstractEventLoop | None = None
        self._engine_lock: asyncio.Lock | None = None
        self._ws = None
        self._stop_flag = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def allow_on_battery(self) -> bool:
        return bool(self.backoff_policy.get("allow_on_battery", not IS_MAC))

    def _notify_ui(self) -> None:
        if self.on_state_change:
            try:
                self.on_state_change()
            except Exception:
                pass

    def save_local_prefs(self) -> None:
        try:
            self.cfg["paused"] = self.paused
            self.cfg["idle_unload_sec"] = self.idle_unload_sec
            self.cfg["allow_on_battery"] = self.allow_on_battery
            self.cfg["backoff_policy"] = self.backoff_policy
            self.config_path.write_text(json.dumps(self.cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception as exc:
            logging.warning("Failed saving local prefs: %s", exc)

    # ---------- Thread-safe controls for System Tray ----------

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self._run_thread, name="WorkerNodeLoop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_flag.set()
        self._kill_proc_sync()
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)

    def trigger_wake(self) -> None:
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._safe_wake(), self._loop)

    def trigger_unload(self) -> None:
        if self._loop:
            asyncio.run_coroutine_threadsafe(self.unload_engine(), self._loop)

    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        self.save_local_prefs()
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._push_tray_override(), self._loop)
            if paused and self.active_requests == 0:
                asyncio.run_coroutine_threadsafe(self.unload_engine(), self._loop)
        self._notify_ui()

    def set_allow_on_battery(self, allow: bool) -> None:
        self.backoff_policy["allow_on_battery"] = allow
        self.save_local_prefs()
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._push_tray_override(), self._loop)
        self._notify_ui()

    async def _push_tray_override(self) -> None:
        await self._evaluate_telemetry_and_backoff()
        if self._ws:
            try:
                await self._ws.send(
                    json.dumps(
                        {
                            "type": "tray_override",
                            "paused": self.paused,
                            "allow_on_battery": self.allow_on_battery,
                            "backoff_policy": self.backoff_policy,
                        },
                        ensure_ascii=False,
                    )
                )
                await self._send_telemetry()
            except Exception:
                pass

    # ---------- Engine Lifecycle ----------

    def _is_proc_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _kill_proc_sync(self) -> None:
        p = self.proc
        self.proc = None
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=4)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    async def unload_engine(self) -> None:
        assert self._engine_lock is not None
        async with self._engine_lock:
            await asyncio.to_thread(self._kill_proc_sync)
            self.engine_state = "backoff" if self.backoff_reasons else "cold"
            self._notify_ui()
            await self._send_telemetry()
            logging.info("Engine unloaded -> state=%s (0 MB GPU residency)", self.engine_state)

    async def ensure_engine_hot(self) -> None:
        assert self._engine_lock is not None
        if self.paused:
            raise RuntimeError("节点已手动暂停接单")
        if self.backoff_reasons:
            raise RuntimeError(f"节点处于资源退避状态: {', '.join(self.backoff_reasons)}")

        async with self._engine_lock:
            if self._is_proc_alive() and self.engine_state == "hot":
                self.last_used_at = time.time()
                return

            await asyncio.to_thread(self._kill_proc_sync)
            self.engine_state = "warming"
            self._notify_ui()
            await self._send_telemetry()

            def _on_dl(status: str) -> None:
                self.bootstrap_status = status
                self._notify_ui()

            try:
                llama_bin, model_path = await asyncio.to_thread(BS.ensure_runtime, self.config_path, self.cfg, _on_dl)
            except Exception:
                self.bootstrap_status = ""
                self.engine_state = "cold"
                self._notify_ui()
                raise

            total_ctx = self.ctx_per_slot * self.max_concurrency
            cmd = [
                str(llama_bin),
                "-m", str(model_path),
                "--host", "127.0.0.1",
                "--port", str(self.local_port),
                "-ngl", "99",
                "-c", str(total_ctx),
                "-np", str(self.max_concurrency),
                "--cache-ram", "0",
                "--no-webui",
            ]
            env = dict(os.environ)
            if IS_WIN:
                env["PATH"] = f"{llama_bin.parent};{env.get('PATH', '')}"

            logging.info(
                "Cold-starting llama-server on 127.0.0.1:%d (ctx=%d, slots=%d) ...",
                self.local_port,
                total_ctx,
                self.max_concurrency,
            )
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(llama_bin.parent),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
            )

            health_url = f"http://127.0.0.1:{self.local_port}/health"
            async with httpx.AsyncClient(timeout=2.5, trust_env=False) as client:
                for _ in range(180):
                    if not self._is_proc_alive():
                        rc = self.proc.returncode if self.proc else -1
                        self.engine_state = "cold"
                        self._notify_ui()
                        raise RuntimeError(f"llama-server 意外退出 (code={rc})")
                    try:
                        if (await client.get(health_url)).status_code == 200:
                            self.engine_state = "hot"
                            self.last_used_at = time.time()
                            self._notify_ui()
                            await self._send_telemetry()
                            logging.info("llama-server is HOT and ready.")
                            return
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.5)

            await asyncio.to_thread(self._kill_proc_sync)
            self.engine_state = "cold"
            self._notify_ui()
            raise RuntimeError("llama-server 冷启动预热超时")

    # ---------- Unified Configurable Backoff Evaluator ----------

    def _evaluate_backoff(self, t: dict, is_hot: bool) -> list[str]:
        bp = self.backoff_policy
        if not bp.get("enabled", True):
            self._high_load_streak = 0
            self._calm_load_streak = 0
            self._load_backoff_active = False
            return []

        reasons: list[str] = []
        # 1. Battery power check (macOS / laptops)
        if t.get("has_battery") and t.get("on_battery") and not bp.get("allow_on_battery", False):
            reasons.append(f"电池供电自动退避 ({t.get('battery_percent', '?')}%)")

        # 2. RAM & macOS VM pressure check (only level>=4 CRITICAL; level=2 WARN is common with cached files)
        if IS_MAC and int(t.get("vm_pressure_level", 1)) >= 4:
            reasons.append(f"macOS 内存严重压力告警 (level={t['vm_pressure_level']})")
        ram_min = float(bp.get("min_free_ram_mb", 2400))
        eff_ram_min = ram_min * 0.55 if is_hot else ram_min
        if t["ram_free_mb"] < eff_ram_min:
            reasons.append(f"剩余内存不足 ({int(t['ram_free_mb'])}MB < {int(eff_ram_min)}MB)")

        # 3. Dedicated VRAM check (Windows NVIDIA CUDA)
        if IS_WIN and t.get("vram_total_mb", 0) > 0:
            vram_min = float(bp.get("min_free_vram_mb", 2200))
            eff_vram_min = vram_min * 0.55 if is_hot else vram_min
            if t["vram_free_mb"] < eff_vram_min:
                reasons.append(f"剩余显存不足 ({int(t['vram_free_mb'])}MB < {int(eff_vram_min)}MB)")

        # 4. External sustained GPU / CPU high load with hysteresis
        gpu_limit = float(bp.get("max_gpu_util_pct", 80))
        cpu_limit = float(bp.get("max_cpu_util_pct", 85))
        trig_ticks = max(1, round(float(bp.get("trigger_seconds", 9)) / self.POLL_INTERVAL_SEC))
        rec_ticks = max(1, round(float(bp.get("recover_seconds", 15)) / self.POLL_INTERVAL_SEC))

        if self.active_requests == 0 and (t["gpu_util_percent"] > gpu_limit or t["ext_cpu_percent"] > cpu_limit):
            self._high_load_streak += 1
            self._calm_load_streak = 0
            if self._high_load_streak >= trig_ticks:
                self._load_backoff_active = True
        else:
            self._high_load_streak = 0
            if self._load_backoff_active:
                if t["gpu_util_percent"] < gpu_limit * 0.75 and t["ext_cpu_percent"] < cpu_limit * 0.75:
                    self._calm_load_streak += 1
                    if self._calm_load_streak >= rec_ticks:
                        self._load_backoff_active = False
                        self._calm_load_streak = 0
                else:
                    self._calm_load_streak = 0

        if self._load_backoff_active:
            reasons.append(f"外部高负载退避 (GPU {int(t['gpu_util_percent'])}% / CPU {int(t['ext_cpu_percent'])}%)")
        return reasons

    async def _evaluate_telemetry_and_backoff(self) -> None:
        pid = self.proc.pid if self._is_proc_alive() else None
        t = await asyncio.to_thread(self.probe.sample, pid)
        t["idle_seconds"] = round(max(0.0, time.time() - self.last_used_at), 1) if (self._is_proc_alive() and self.last_used_at) else 0.0
        self.telemetry = t

        is_hot = self._is_proc_alive()
        prev_sig = (self.engine_state, tuple(self.backoff_reasons))
        self.backoff_reasons = self._evaluate_backoff(t, is_hot)

        if self.backoff_reasons:
            if self.active_requests == 0 and is_hot and self.backoff_policy.get("unload_on_backoff", True):
                logging.info("Backoff triggered (%s) -> unloading llama-server", "; ".join(self.backoff_reasons))
                await asyncio.to_thread(self._kill_proc_sync)
            self.engine_state = "backoff"
        elif self.engine_state != "warming":
            self.engine_state = "hot" if self._is_proc_alive() else "cold"

        if (
            self._is_proc_alive()
            and self.engine_state == "hot"
            and self.active_requests == 0
            and self.idle_unload_sec > 0
            and self.last_used_at
            and (time.time() - self.last_used_at) > self.idle_unload_sec
        ):
            logging.info("Idle for >%ds -> auto-unloading llama-server to cold state", self.idle_unload_sec)
            await self.unload_engine()

        if (self.engine_state, tuple(self.backoff_reasons)) != prev_sig:
            self._notify_ui()

    async def _send_telemetry(self) -> None:
        if not self._ws:
            return
        try:
            await self._ws.send(
                json.dumps(
                    {
                        "type": "telemetry",
                        "engine_state": self.engine_state,
                        "paused": self.paused,
                        "allow_on_battery": self.allow_on_battery,
                        "backoff_policy": self.backoff_policy,
                        "backoff_reasons": self.backoff_reasons,
                        "telemetry": self.telemetry,
                        "last_tps": round(self.last_tps, 1),
                    },
                    ensure_ascii=False,
                )
            )
        except Exception:
            pass

    async def _telemetry_loop(self) -> None:
        while not self._stop_flag.is_set():
            try:
                await self._evaluate_telemetry_and_backoff()
                await self._send_telemetry()
            except Exception as exc:
                logging.debug("Telemetry tick error: %s", exc)
            await asyncio.sleep(self.POLL_INTERVAL_SEC)

    # ---------- Inference Execution ----------

    async def _handle_infer(self, msg: dict) -> None:
        req_id = msg["req_id"]
        self.active_requests += 1
        self._notify_ui()
        t0 = time.perf_counter()
        out_chars = 0
        usage: dict = {}
        try:
            await self.ensure_engine_hot()
            url = f"http://127.0.0.1:{self.local_port}/v1/chat/completions"
            payload = {
                "model": "hy-mt2-1.8b",
                "messages": msg.get("messages") or [],
                "temperature": float(msg.get("temperature", 0.1)),
                "max_tokens": int(msg.get("max_tokens", 1024)),
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            gen_t0: float | None = None
            async with httpx.AsyncClient(timeout=90.0, trust_env=False) as client:
                async with client.stream("POST", url, json=payload) as resp:
                    if resp.status_code != 200:
                        body = await resp.aread()
                        raise RuntimeError(f"llama-server HTTP {resp.status_code}: {body.decode('utf-8', 'ignore')[:200]}")
                    async for line in resp.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        data_str = line[6:].strip()
                        if data_str == "[DONE]":
                            break
                        chunk = json.loads(data_str)
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        delta = (chunk.get("choices") or [{}])[0].get("delta", {}).get("content") or ""
                        if delta:
                            if gen_t0 is None:
                                gen_t0 = time.perf_counter()
                            out_chars += len(delta)
                            if self._ws:
                                await self._ws.send(json.dumps({"type": "infer_chunk", "req_id": req_id, "delta": delta}, ensure_ascii=False))

            self.last_used_at = time.time()
            self.total_requests += 1
            comp_tok = int(usage.get("completion_tokens") or max(1, out_chars // 2))
            self.last_tps = round(comp_tok / max(0.02, time.perf_counter() - (gen_t0 or t0)), 1)
            if self._ws:
                await self._ws.send(json.dumps({"type": "infer_done", "req_id": req_id, "usage": usage, "tps": self.last_tps}))
        except Exception as exc:
            logging.warning("Inference req %s failed: %s", req_id, exc)
            if self._ws:
                try:
                    await self._ws.send(json.dumps({"type": "infer_error", "req_id": req_id, "error": str(exc)}, ensure_ascii=False))
                except Exception:
                    pass
        finally:
            self.active_requests = max(0, self.active_requests - 1)
            self.last_used_at = time.time()
            self._notify_ui()

    # ---------- Hub WebSocket Supervisor ----------

    async def _ws_supervisor(self) -> None:
        url_idx = 0
        while not self._stop_flag.is_set():
            if not self.node_token or self.node_token.startswith("REPLACE_WITH_"):
                await asyncio.sleep(5.0)
                continue
            ws_url = self.hub_urls[url_idx % len(self.hub_urls)]
            url_idx += 1
            was_connected = False
            try:
                logging.info("Connecting to Hub: %s", ws_url)
                async with websockets.connect(
                    ws_url,
                    additional_headers={"Authorization": f"Bearer {self.node_token}"},
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=8,
                    max_size=8 * 1024 * 1024,
                ) as ws:
                    await self._evaluate_telemetry_and_backoff()
                    await ws.send(
                        json.dumps(
                            {
                                "type": "hello",
                                "token": self.node_token,
                                "node_id": self.node_id,
                                "name": self.name,
                                "platform": self.platform_tag,
                                "gpu_name": self.gpu_name,
                                "default_priority": self.default_priority,
                                "max_concurrency": self.max_concurrency,
                                "engine_state": self.engine_state,
                                "backoff_policy": self.backoff_policy,
                                "backoff_reasons": self.backoff_reasons,
                                "telemetry": self.telemetry,
                            },
                            ensure_ascii=False,
                        )
                    )
                    self._ws = ws
                    self.hub_connected = True
                    was_connected = True
                    self.current_hub_url = ws_url
                    url_idx = 0
                    self._notify_ui()
                    logging.info("Registered with Hub (%s)", ws_url)

                    async for raw in ws:
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        if mtype == "infer_request":
                            asyncio.create_task(self._handle_infer(msg))
                        elif mtype == "config_sync":
                            self.paused = bool(msg.get("paused", self.paused))
                            self.idle_unload_sec = int(msg.get("idle_unload_sec", self.idle_unload_sec))
                            if isinstance(msg.get("backoff_policy"), dict):
                                self.backoff_policy = merge_backoff_policy(msg["backoff_policy"], base=self.backoff_policy)
                            elif "allow_on_battery" in msg:
                                self.backoff_policy["allow_on_battery"] = bool(msg["allow_on_battery"])
                            self.save_local_prefs()
                            if self.paused and self.active_requests == 0 and self._is_proc_alive():
                                asyncio.create_task(self.unload_engine())
                            await self._evaluate_telemetry_and_backoff()
                            await self._send_telemetry()
                            self._notify_ui()
                        elif mtype == "command":
                            cmd = msg.get("command")
                            if cmd == "wake":
                                asyncio.create_task(self._safe_wake())
                            elif cmd == "unload":
                                asyncio.create_task(self.unload_engine())
                            elif cmd == "pause":
                                self.paused = True
                                self.save_local_prefs()
                                if self.active_requests == 0:
                                    asyncio.create_task(self.unload_engine())
                                self._notify_ui()
                            elif cmd == "resume":
                                self.paused = False
                                self.save_local_prefs()
                                await self._evaluate_telemetry_and_backoff()
                                await self._send_telemetry()
                                self._notify_ui()
            except Exception as exc:
                logging.warning("Hub connection lost/failed (%s): %s", ws_url, exc)
            finally:
                self._ws = None
                self.hub_connected = False
                self._notify_ui()
            if not self._stop_flag.is_set():
                delay = 3.0 if (was_connected or url_idx % len(self.hub_urls) == 0) else 0.3
                await asyncio.sleep(delay)

    async def _safe_wake(self) -> None:
        try:
            await self.ensure_engine_hot()
        except Exception as exc:
            logging.warning("Wake skipped/failed: %s", exc)

    async def _async_main(self) -> None:
        self._engine_lock = asyncio.Lock()
        await asyncio.gather(self._telemetry_loop(), self._ws_supervisor())

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._async_main())
        except RuntimeError:
            pass
        finally:
            self._kill_proc_sync()

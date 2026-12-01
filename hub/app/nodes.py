"""Multiplexed WebSocket GPU Node Hub, Smart Scheduler, and Live Backoff Policy Sync."""
import asyncio
from dataclasses import dataclass, field
import json
import secrets
import time
from typing import Any, AsyncIterator

from fastapi import WebSocket

from . import fallback as FB
from . import prompts as P
from . import store as S


@dataclass
class ConnectedNode:
    node_id: str
    name: str
    platform: str
    gpu_name: str
    ws: WebSocket
    connected_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    priority: int = 100
    max_concurrency: int = 2
    engine_state: str = "cold"  # cold | warming | hot | backoff | paused
    backoff_reasons: list[str] = field(default_factory=list)
    paused: bool = False
    idle_unload_sec: int = 600
    backoff_policy: dict[str, Any] = field(default_factory=lambda: dict(S.DEFAULT_BACKOFF_POLICY))
    telemetry: dict[str, Any] = field(default_factory=dict)
    active_requests: int = 0
    total_requests: int = 0
    failed_requests: int = 0
    avg_latency_ms: float = 250.0
    last_tps: float = 0.0
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class NodeManager:
    def __init__(self):
        self.nodes: dict[str, ConnectedNode] = {}
        self.pending_streams: dict[str, asyncio.Queue] = {}
        self.known_nodes_meta: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._slot_cond: asyncio.Condition | None = None
        self._slot_cond_loop: asyncio.AbstractEventLoop | None = None

    def _get_slot_cond(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._slot_cond is None or self._slot_cond_loop is not loop:
            self._slot_cond = asyncio.Condition()
            self._slot_cond_loop = loop
        return self._slot_cond

    async def _notify_slots(self) -> None:
        try:
            cond = self._get_slot_cond()
            async with cond:
                cond.notify_all()
        except RuntimeError:
            pass

    def _load_saved_node_cfg(self, node_id: str, default_priority: int, hello_policy: dict | None = None) -> dict:
        settings = S.get_settings()
        base_policy = S.sanitize_backoff_policy(settings.get("default_backoff_policy"))
        with S.rdb() as c:
            row = c.execute("SELECT * FROM node_configs WHERE node_id=?", (node_id,)).fetchone()
        if row:
            d = dict(row)
            saved_bp = None
            if d.get("backoff_json"):
                try:
                    saved_bp = json.loads(d["backoff_json"])
                except ValueError:
                    saved_bp = None
            policy = S.sanitize_backoff_policy(saved_bp, base=base_policy)
            # Keep backward compatibility with legacy allow_on_battery column
            if saved_bp is None:
                policy["allow_on_battery"] = bool(d.get("allow_on_battery", 0))
            d["backoff_policy"] = policy
            return d

        policy = S.sanitize_backoff_policy(hello_policy, base=base_policy)
        default_idle = int(settings.get("node_idle_unload_sec", 600))
        now = time.time()
        with S.db() as c:
            c.execute(
                """
                INSERT OR IGNORE INTO node_configs
                (node_id, priority, paused, idle_unload_sec, allow_on_battery, backoff_json, updated_at)
                VALUES (?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    node_id,
                    default_priority,
                    default_idle,
                    1 if policy["allow_on_battery"] else 0,
                    json.dumps(policy, ensure_ascii=False),
                    now,
                ),
            )
        return {
            "node_id": node_id,
            "priority": default_priority,
            "paused": 0,
            "idle_unload_sec": default_idle,
            "backoff_policy": policy,
        }

    async def register(self, ws: WebSocket, hello: dict) -> ConnectedNode:
        node_id = str(hello.get("node_id") or "unknown").strip()[:64]
        name = str(hello.get("name") or node_id).strip()[:80]
        platform = str(hello.get("platform") or "unknown")[:64]
        gpu_name = str(hello.get("gpu_name") or "GPU")[:120]
        is_cuda = "cuda" in platform.lower() or "win" in platform.lower()
        default_prio = int(hello.get("default_priority", 100 if is_cuda else 80))

        hello_bp = dict(hello.get("backoff_policy") or {})
        if "allow_on_battery" not in hello_bp and is_cuda:
            hello_bp["allow_on_battery"] = True

        cfg = self._load_saved_node_cfg(node_id, default_prio, hello_bp)
        node = ConnectedNode(
            node_id=node_id,
            name=name,
            platform=platform,
            gpu_name=gpu_name,
            ws=ws,
            priority=int(cfg["priority"]),
            max_concurrency=max(1, int(hello.get("max_concurrency", 2))),
            paused=bool(cfg["paused"]),
            idle_unload_sec=int(cfg["idle_unload_sec"]),
            backoff_policy=cfg["backoff_policy"],
            engine_state=str(hello.get("engine_state", "cold")),
            backoff_reasons=list(hello.get("backoff_reasons", [])),
            telemetry=dict(hello.get("telemetry", {})),
        )
        async with self._lock:
            old = self.nodes.get(node_id)
            if old and old.ws is not ws:
                try:
                    await old.ws.close(code=1012)
                except Exception:
                    pass
            self.nodes[node_id] = node
            self.known_nodes_meta[node_id] = {
                "node_id": node_id,
                "name": name,
                "platform": platform,
                "gpu_name": gpu_name,
                "last_seen_at": time.time(),
            }

        await self._push_config(node)
        await self._notify_slots()
        return node

    async def _push_config(self, node: ConnectedNode) -> None:
        await self.send_json(
            node,
            {
                "type": "config_sync",
                "paused": node.paused,
                "idle_unload_sec": node.idle_unload_sec,
                "allow_on_battery": bool(node.backoff_policy.get("allow_on_battery", False)),
                "backoff_policy": node.backoff_policy,
            },
        )

    async def unregister(self, node: ConnectedNode) -> None:
        async with self._lock:
            if self.nodes.get(node.node_id) is node:
                self.nodes.pop(node.node_id, None)
            if node.node_id in self.known_nodes_meta:
                self.known_nodes_meta[node.node_id]["last_seen_at"] = time.time()
        await self._notify_slots()

    async def send_json(self, node: ConnectedNode, payload: dict) -> None:
        async with node.send_lock:
            await node.ws.send_text(json.dumps(payload, ensure_ascii=False))

    async def handle_node_loop(self, node: ConnectedNode) -> None:
        try:
            while True:
                msg = json.loads(await node.ws.receive_text())
                node.last_seen_at = time.time()
                if node.node_id in self.known_nodes_meta:
                    self.known_nodes_meta[node.node_id]["last_seen_at"] = node.last_seen_at
                mtype = msg.get("type")
                if mtype == "telemetry":
                    prev_state = (node.engine_state, node.paused)
                    node.engine_state = str(msg.get("engine_state", node.engine_state))
                    node.backoff_reasons = list(msg.get("backoff_reasons", []))
                    if "paused" in msg:
                        node.paused = bool(msg["paused"])
                    if isinstance(msg.get("backoff_policy"), dict):
                        node.backoff_policy = S.sanitize_backoff_policy(msg["backoff_policy"], base=node.backoff_policy)
                    elif "allow_on_battery" in msg:
                        node.backoff_policy["allow_on_battery"] = bool(msg["allow_on_battery"])
                    node.telemetry = dict(msg.get("telemetry", {}))
                    if msg.get("last_tps"):
                        node.last_tps = float(msg["last_tps"])
                    if (node.engine_state, node.paused) != prev_state:
                        await self._notify_slots()
                elif mtype in ("infer_chunk", "infer_done", "infer_error"):
                    q = self.pending_streams.get(msg.get("req_id", ""))
                    if q is not None:
                        await q.put(msg)
                elif mtype == "tray_override":
                    if "paused" in msg:
                        node.paused = bool(msg["paused"])
                    if isinstance(msg.get("backoff_policy"), dict):
                        node.backoff_policy = S.sanitize_backoff_policy(msg["backoff_policy"], base=node.backoff_policy)
                    if "allow_on_battery" in msg:
                        node.backoff_policy["allow_on_battery"] = bool(msg["allow_on_battery"])
                    with S.db() as c:
                        c.execute(
                            """
                            UPDATE node_configs
                            SET paused=?, allow_on_battery=?, backoff_json=?, updated_at=?
                            WHERE node_id=?
                            """,
                            (
                                1 if node.paused else 0,
                                1 if node.backoff_policy.get("allow_on_battery") else 0,
                                json.dumps(node.backoff_policy, ensure_ascii=False),
                                time.time(),
                                node.node_id,
                            ),
                        )
                elif mtype == "ping":
                    await self.send_json(node, {"type": "pong", "ts": time.time()})
        finally:
            await self.unregister(node)

    def list_nodes_view(self) -> list[dict]:
        out: list[dict] = []
        seen = set()
        now = time.time()
        for nid, n in sorted(self.nodes.items(), key=lambda kv: (-kv[1].priority, kv[0])):
            seen.add(nid)
            out.append(
                {
                    "node_id": n.node_id,
                    "name": n.name,
                    "online": True,
                    "platform": n.platform,
                    "gpu_name": n.gpu_name,
                    "priority": n.priority,
                    "max_concurrency": n.max_concurrency,
                    "engine_state": "paused" if n.paused else n.engine_state,
                    "paused": n.paused,
                    "allow_on_battery": bool(n.backoff_policy.get("allow_on_battery", False)),
                    "idle_unload_sec": n.idle_unload_sec,
                    "backoff_policy": n.backoff_policy,
                    "backoff_reasons": n.backoff_reasons,
                    "active_requests": n.active_requests,
                    "total_requests": n.total_requests,
                    "failed_requests": n.failed_requests,
                    "avg_latency_ms": round(n.avg_latency_ms, 1),
                    "last_tps": round(n.last_tps, 1),
                    "last_seen_ago_sec": round(now - n.last_seen_at, 1),
                    "telemetry": n.telemetry,
                }
            )
        for nid, meta in self.known_nodes_meta.items():
            if nid not in seen:
                out.append(
                    {
                        "node_id": nid,
                        "name": meta["name"],
                        "online": False,
                        "platform": meta["platform"],
                        "gpu_name": meta["gpu_name"],
                        "engine_state": "offline",
                        "backoff_reasons": [],
                        "backoff_policy": dict(S.DEFAULT_BACKOFF_POLICY),
                        "active_requests": 0,
                        "last_seen_ago_sec": round(now - meta["last_seen_at"], 1),
                        "telemetry": {},
                    }
                )
        return out

    def eligible_nodes(self, exclude: set[str] | None = None) -> list[ConnectedNode]:
        now = time.time()
        skip = exclude or set()
        eligible = [
            n
            for n in self.nodes.values()
            if n.node_id not in skip
            and not n.paused
            and n.engine_state not in ("backoff", "paused")
            and now - n.last_seen_at <= 30
        ]
        eligible.sort(
            key=lambda n: (
                -(2 if n.engine_state == "hot" else (1 if n.engine_state == "warming" else 0)),
                -n.priority,
                n.active_requests,
                n.avg_latency_ms,
            )
        )
        return eligible

    def select_candidates(self, exclude: set[str] | None = None) -> list[ConnectedNode]:
        return [n for n in self.eligible_nodes(exclude=exclude) if n.active_requests < n.max_concurrency]

    def has_gpu_capacity(self) -> bool:
        return len(self.eligible_nodes()) > 0

    async def acquire_candidate(self, exclude: set[str] | None = None, wait_timeout_sec: float = 15.0) -> ConnectedNode | None:
        """Reserve a free slot on the best eligible GPU node; wait briefly if GPU nodes are online but momentarily full."""
        cond = self._get_slot_cond()
        deadline = time.monotonic() + max(0.0, wait_timeout_sec)
        async with cond:
            while True:
                free = self.select_candidates(exclude=exclude)
                if free:
                    node = free[0]
                    node.active_requests += 1
                    return node
                if not self.eligible_nodes(exclude=exclude):
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(cond.wait(), timeout=min(1.0, remaining))
                except asyncio.TimeoutError:
                    pass

    async def release_candidate(self, node: ConnectedNode) -> None:
        node.active_requests = max(0, node.active_requests - 1)
        await self._notify_slots()

    async def control_node(self, node_id: str, action: str, params: dict | None = None) -> dict:
        params = params or {}
        node = self.nodes.get(node_id)
        if action == "update_config":
            with S.rdb() as c:
                cur = c.execute("SELECT * FROM node_configs WHERE node_id=?", (node_id,)).fetchone()
            base_bp = node.backoff_policy if node else dict(S.DEFAULT_BACKOFF_POLICY)
            if not node and cur and cur["backoff_json"]:
                try:
                    base_bp = S.sanitize_backoff_policy(json.loads(cur["backoff_json"]))
                except ValueError:
                    pass

            bp_patch = dict(params.get("backoff_policy") or {})
            if "allow_on_battery" in params:
                bp_patch["allow_on_battery"] = bool(params["allow_on_battery"])
            new_bp = S.sanitize_backoff_policy(bp_patch, base=base_bp)

            prio = int(params.get("priority", node.priority if node else (cur["priority"] if cur else 100)))
            idle_sec = max(
                30,
                int(params.get("idle_unload_sec", node.idle_unload_sec if node else (cur["idle_unload_sec"] if cur else 600))),
            )
            paused = bool(params.get("paused", node.paused if node else (cur["paused"] if cur else False)))

            with S.db() as c:
                c.execute(
                    """
                    INSERT INTO node_configs
                    (node_id, priority, paused, idle_unload_sec, allow_on_battery, backoff_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                        priority=excluded.priority,
                        paused=excluded.paused,
                        idle_unload_sec=excluded.idle_unload_sec,
                        allow_on_battery=excluded.allow_on_battery,
                        backoff_json=excluded.backoff_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        node_id,
                        prio,
                        1 if paused else 0,
                        idle_sec,
                        1 if new_bp["allow_on_battery"] else 0,
                        json.dumps(new_bp, ensure_ascii=False),
                        time.time(),
                    ),
                )
            if node:
                node.priority = prio
                node.idle_unload_sec = idle_sec
                node.paused = paused
                node.backoff_policy = new_bp
                await self._push_config(node)
                await self._notify_slots()
            return {"ok": True, "backoff_policy": new_bp}

        if not node:
            raise RuntimeError("节点当前不在线")

        if action in ("pause", "resume"):
            node.paused = action == "pause"
            with S.db() as c:
                c.execute("UPDATE node_configs SET paused=?, updated_at=? WHERE node_id=?", (1 if node.paused else 0, time.time(), node_id))
            await self.send_json(node, {"type": "command", "command": action})
            await self._notify_slots()
            return {"ok": True, "paused": node.paused}

        if action in ("wake", "unload"):
            await self.send_json(node, {"type": "command", "command": action})
            return {"ok": True, "command": action}

        raise ValueError(f"Unsupported node action: {action}")

    async def stream_chat_on_node(
        self,
        node: ConnectedNode,
        messages: list[dict],
        temperature: float = 0.1,
        max_tokens: int = 1024,
        timeout_sec: float = 95.0,
        slot_acquired: bool = False,
    ) -> AsyncIterator[dict]:
        req_id = "req_" + secrets.token_hex(8)
        q: asyncio.Queue = asyncio.Queue()
        self.pending_streams[req_id] = q
        if not slot_acquired:
            node.active_requests += 1
        t0 = time.perf_counter()
        try:
            await self.send_json(
                node,
                {
                    "type": "infer_request",
                    "req_id": req_id,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "stream": True,
                },
            )
            while True:
                msg = await asyncio.wait_for(q.get(), timeout=timeout_sec)
                mtype = msg.get("type")
                if mtype == "infer_chunk":
                    delta = msg.get("delta", "")
                    if delta:
                        yield {"type": "delta", "delta": delta, "node_id": node.node_id, "node_name": node.name}
                elif mtype == "infer_done":
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    node.total_requests += 1
                    node.avg_latency_ms = node.avg_latency_ms * 0.8 + elapsed_ms * 0.2
                    if msg.get("tps"):
                        node.last_tps = float(msg["tps"])
                    yield {
                        "type": "done",
                        "node_id": node.node_id,
                        "node_name": node.name,
                        "usage": msg.get("usage") or {},
                        "latency_ms": round(elapsed_ms, 1),
                        "tps": msg.get("tps", 0.0),
                    }
                    break
                elif mtype == "infer_error":
                    node.failed_requests += 1
                    raise RuntimeError(str(msg.get("error") or "Node inference error"))
        finally:
            self.pending_streams.pop(req_id, None)
            if not slot_acquired:
                await self.release_candidate(node)

    async def complete_chat(
        self,
        messages: list[dict],
        temperature: float = 0.1,
        max_tokens: int = 1024,
        allow_cpu_fallback: bool = True,
        fallback_raw_text: str | None = None,
        fallback_target_lang: str = "zh",
        slot_wait_sec: float = 15.0,
    ) -> dict:
        settings = S.get_settings()
        timeout_sec = float(settings.get("cold_start_timeout_sec", 90)) + 15.0
        last_err: Exception | None = None
        tried: set[str] = set()

        while True:
            node = await self.acquire_candidate(exclude=tried, wait_timeout_sec=slot_wait_sec)
            if node is None:
                break
            tried.add(node.node_id)
            try:
                parts: list[str] = []
                done_meta: dict = {}
                async for ev in self.stream_chat_on_node(
                    node,
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout_sec=timeout_sec,
                    slot_acquired=True,
                ):
                    if ev["type"] == "delta":
                        parts.append(ev["delta"])
                    elif ev["type"] == "done":
                        done_meta = ev
                text = P.clean_translation_output("".join(parts))
                prompt_tok = sum(len(str(m.get("content", ""))) // 3 for m in messages)
                comp_tok = max(1, len(text) // 2)
                return {
                    "text": text,
                    "backend": node.node_id,
                    "backend_name": node.name,
                    "usage": done_meta.get("usage")
                    or {"prompt_tokens": prompt_tok, "completion_tokens": comp_tok, "total_tokens": prompt_tok + comp_tok},
                    "tps": done_meta.get("tps", 0.0),
                    "fallback": False,
                }
            except Exception as exc:
                last_err = exc
            finally:
                await self.release_candidate(node)

        if allow_cpu_fallback and settings.get("cpu_fallback_enabled", True) and FB.FALLBACK.available():
            src_text = fallback_raw_text
            if src_text is None and messages:
                src_text = P.extract_nmt_fallback_text(messages, settings)
            if src_text:
                out = await FB.FALLBACK.translate_texts([src_text], source_lang="en", target_lang=fallback_target_lang)
                text = out[0] if out else ""
                p_tok, c_tok = max(1, len(src_text) // 4), max(1, len(text) // 2)
                return {
                    "text": text,
                    "backend": "linguaspark-cpu-fallback",
                    "backend_name": "Hub CPU Fallback (LinguaSpark)",
                    "usage": {"prompt_tokens": p_tok, "completion_tokens": c_tok, "total_tokens": p_tok + c_tok},
                    "tps": 0.0,
                    "fallback": True,
                }

        reason = f"（最后错误: {last_err}）" if last_err else ""
        raise RuntimeError(f"当前无可用 GPU 翻译节点（均离线或处于退避状态），且 CPU 兜底不可用{reason}")


NODES = NodeManager()

"""Unit tests for Hy-MT2 Hub prompts, backoff policy sanitization, cache, and API endpoints."""
import os
from pathlib import Path
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "hub"))
sys.path.insert(0, str(REPO_ROOT / "node"))


def test_prompts_and_code_protection():
    from app import prompts as P
    from app import store as S

    settings = dict(S.DEFAULT_SETTINGS)
    msgs = P.build_translation_messages("Run `cargo test` in `src/main.rs`.", "en", "zh", "dev", settings)
    assert len(msgs) == 1 and msgs[0]["role"] == "user"
    assert "cargo test" in msgs[0]["content"]

    adapted = P.adapt_chat_messages([{"role": "user", "content": "Hello world"}], "hy-mt2-dev", settings)
    assert "简体中文" in adapted[0]["content"]

    # Explicit system prompt should pass through untouched
    custom = [{"role": "system", "content": "You are a translator."}, {"role": "user", "content": "Hi"}]
    assert P.adapt_chat_messages(custom, "hy-mt2-dev", settings) == custom

    masked, toks = P.protect_code_spans("Run `cargo test --release` on `src/app.py` and https://example.com")
    assert "`cargo test --release`" not in masked
    assert P.restore_code_spans(masked, toks) == "Run `cargo test --release` on `src/app.py` and https://example.com"

    # NMT fallback prompt protection: never leak/translate client LLM prompts
    client_en_prompt = (
        "Translate the following technical text into natural, accurate, concise Simplified Chinese. "
        "Keep code identifiers unchanged. Output only the translation:\n\n"
        "Fixer 1: Auth & Session Timeout Fixes"
    )
    assert P.extract_nmt_fallback_text([{"role": "user", "content": client_en_prompt}], settings) == "Fixer 1: Auth & Session Timeout Fixes"

    client_zh_prompt = "将以下技术文本翻译为简体中文，只输出译文：\nFixer 2: Timeline 60fps"
    assert P.extract_nmt_fallback_text([{"role": "user", "content": client_zh_prompt}], settings) == "Fixer 2: Timeline 60fps"

    # System translation prompt + raw user text -> clean extraction
    sys_trans = [
        {"role": "system", "content": "You are a technical translator. Translate to Simplified Chinese."},
        {"role": "user", "content": "Fixer 3: 3D chart crash fix"},
    ]
    assert P.extract_nmt_fallback_text(sys_trans, settings) == "Fixer 3: 3D chart crash fix"

    # Non-translation system prompt or unsplittable instruction -> refuse NMT (None)
    assert P.extract_nmt_fallback_text([{"role": "system", "content": "You are a Python tutor."}, {"role": "user", "content": "Explain GIL"}], settings) is None
    assert P.extract_nmt_fallback_text([{"role": "user", "content": "Translate 'hello' into Chinese without explanation."}], settings) is None
    assert P.extract_nmt_fallback_text([{"role": "user", "content": "Translate the following into English:\n\n你好世界"}], settings) is None
    assert P.extract_nmt_fallback_text([{"role": "user", "content": "Plain source text"}], settings) == "Plain source text"


def test_gpu_slot_wait_queue():
    import asyncio
    from app.nodes import ConnectedNode, NodeManager

    async def _run():
        mgr = NodeManager()
        node = ConnectedNode(
            node_id="gpu-1",
            name="GPU 1",
            platform="win-x64-cuda12.4",
            gpu_name="RTX",
            ws=None,  # type: ignore[arg-type]
            max_concurrency=1,
            engine_state="hot",
        )
        mgr.nodes["gpu-1"] = node

        # First caller takes the only slot immediately
        first = await mgr.acquire_candidate(wait_timeout_sec=1.0)
        assert first is node and node.active_requests == 1

        # Second caller waits until first releases instead of falling back to CPU
        async def _release_soon():
            await asyncio.sleep(0.05)
            await mgr.release_candidate(node)

        releaser = asyncio.create_task(_release_soon())
        second = await mgr.acquire_candidate(wait_timeout_sec=1.0)
        await releaser
        assert second is node and node.active_requests == 1
        await mgr.release_candidate(node)
        assert node.active_requests == 0

        # When all nodes are in backoff, acquire returns None immediately (no full timeout wait)
        node.engine_state = "backoff"
        assert await mgr.acquire_candidate(wait_timeout_sec=2.0) is None

    asyncio.run(_run())


def test_backoff_policy_sanitization_and_hysteresis(tmp_path):
    from app import store as S
    from worker_core import WorkerNodeAgent, merge_backoff_policy

    p = S.sanitize_backoff_policy({"min_free_ram_mb": 100, "max_gpu_util_pct": 150, "trigger_seconds": 12, "allow_on_battery": True})
    assert p["min_free_ram_mb"] == 512
    assert p["max_gpu_util_pct"] == 100
    assert p["trigger_seconds"] == 12
    assert p["allow_on_battery"] is True

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        '{"node_id":"t1","name":"Test","hub_ws_urls":["ws://127.0.0.1:9189/api/node/ws"],'
        '"node_token":"tok","backoff_policy":{"enabled":true,"allow_on_battery":false,'
        '"min_free_ram_mb":2000,"max_gpu_util_pct":80,"max_cpu_util_pct":85,"trigger_seconds":6,"recover_seconds":6}}',
        encoding="utf-8",
    )
    agent = WorkerNodeAgent(cfg_path)
    base_t = {
        "has_battery": True,
        "on_battery": False,
        "battery_percent": 95,
        "vm_pressure_level": 1,
        "ram_free_mb": 6000.0,
        "vram_total_mb": 0.0,
        "vram_free_mb": 0.0,
        "gpu_util_percent": 10.0,
        "ext_cpu_percent": 10.0,
    }
    assert agent._evaluate_backoff(base_t, is_hot=False) == []

    # Battery backoff
    assert len(agent._evaluate_backoff({**base_t, "on_battery": True}, is_hot=False)) == 1
    agent.backoff_policy["allow_on_battery"] = True
    assert agent._evaluate_backoff({**base_t, "on_battery": True}, is_hot=False) == []

    # Sustained high GPU load (trigger_seconds=6 -> 2 ticks)
    busy_t = {**base_t, "gpu_util_percent": 90.0}
    assert agent._evaluate_backoff(busy_t, is_hot=False) == []
    assert len(agent._evaluate_backoff(busy_t, is_hot=False)) == 1
    # Calm recovery (recover_seconds=6 -> 2 ticks below 75% of 80 = 60%)
    calm_t = {**base_t, "gpu_util_percent": 20.0}
    assert len(agent._evaluate_backoff(calm_t, is_hot=False)) == 1
    assert agent._evaluate_backoff(calm_t, is_hot=False) == []

    # macOS VM pressure: level=2 (WARN) must not falsely lock out node; level=4 (CRITICAL) must back off
    import worker_core as WC
    if WC.IS_MAC:
        assert agent._evaluate_backoff({**base_t, "vm_pressure_level": 2}, is_hot=False) == []
        assert len(agent._evaluate_backoff({**base_t, "vm_pressure_level": 4}, is_hot=False)) == 1

    # Disable backoff completely
    agent.backoff_policy = merge_backoff_policy({"enabled": False}, agent.backoff_policy)
    assert agent._evaluate_backoff({**base_t, "ram_free_mb": 100.0, "gpu_util_percent": 99.0}, is_hot=False) == []


def test_hub_sqlite_cache_and_api_auth(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import config as C
    from app import store as S

    monkeypatch.setattr(C, "DATA_DIR", tmp_path)
    monkeypatch.setattr(C, "DB_PATH", tmp_path / "translate.db")
    monkeypatch.setattr(C, "CLUSTER_SECRETS_PATH", tmp_path / "cluster-secrets.json")
    monkeypatch.setattr(C, "AUTH_REQUIRED", True)
    monkeypatch.setattr(C, "ADMIN_PASSWORD", "test-pass-123")
    S.reset_init_for_tests()
    S.init_db()

    S.store_cache("dev", "en", "zh", "Hello `world`", "你好 `world`", "win-rtx4080")
    hit = S.lookup_cache("dev", "en", "zh", "Hello `world`")
    assert hit is not None and hit["text"] == "你好 `world`"

    from app.main import app

    client = TestClient(app)
    assert client.get("/health").status_code == 200
    assert client.post("/v1/chat/completions", json={"model": "hy-mt2-dev", "messages": [{"role": "user", "content": "hi"}]}).status_code == 401

    sk = S.load_cluster_secrets()["primary_api_key"]
    r_models = client.get("/v1/models", headers={"Authorization": f"Bearer {sk}"})
    assert r_models.status_code == 200
    assert any(m["id"] == "hy-mt2-dev" for m in r_models.json()["data"])

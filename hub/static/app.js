let latestOverview = null;
let settingsLoaded = false;
let revealedNodeToken = "";
let showJoinTokenPlain = false;
let renderedNodeKey = "";

const $ = (id) => document.getElementById(id);

function toast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { el.style.display = "none"; }, 2800);
}

function fmtTime(ts) {
  return ts ? new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false }) : "-";
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
}

const STATE_MAP = {
  hot: ["st-hot", "🟢 热备就绪 (HOT)"],
  cold: ["st-cold", "💤 冷启动休眠 (0MB显存)"],
  warming: ["st-warming", "🟡 正在预热加载..."],
  backoff: ["st-backoff", "🟠 自动退避保护中"],
  paused: ["st-paused", "⏸ 已手动暂停"],
  offline: ["st-offline", "⚫ 离线"]
};

function stateBadgeHtml(st) {
  const [cls, txt] = STATE_MAP[st] || ["st-offline", st];
  return `<span class="state-badge ${cls}">${txt}</span>`;
}

// Tab switching
document.querySelectorAll("#navTabs button").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#navTabs button").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    $("tab-" + btn.dataset.tab).classList.add("active");
    if (btn.dataset.tab === "keys") loadKeys();
    if (btn.dataset.tab === "async") loadJobs();
  });
});

function initSnippets() {
  const origin = location.origin;
  $("originLabel").textContent = origin;
  $("snOpenAI").textContent =
`curl ${origin}/v1/chat/completions \\
  -H "Authorization: Bearer YOUR_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model":"hy-mt2-dev","stream":true,"messages":[{"role":"user","content":"Hello from llama-server!"}]}'`;

  $("snAnthropic").textContent =
`curl ${origin}/v1/messages \\
  -H "x-api-key: YOUR_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model":"hy-mt2-dev","max_tokens":512,"messages":[{"role":"user","content":"Check GPU memory pressure."}]}'`;

  $("snPlugins").textContent =
`沉浸式翻译 (自定义/MTran): ${origin}/imme?token=YOUR_API_KEY
简洁 JSON 接口: POST ${origin}/translate  {"to":"zh","text":"..."}
DeepLX 接口:    POST ${origin}/deeplx     {"target_lang":"ZH","text":"..."}
异步批量队列:   POST ${origin}/v1/async/translations  {"texts":["..."],"to":"zh"}`;
}

async function copySnippet(elId) {
  try {
    await navigator.clipboard.writeText($(elId).textContent);
    toast("已复制到剪贴板");
  } catch {
    toast("复制失败，请手动选中复制");
  }
}

async function fetchOverview() {
  try {
    const r = await fetch("/api/admin/overview");
    if (r.status === 401) { location.href = "/login"; return; }
    if (!r.ok) return;
    const d = await r.json();
    latestOverview = d;
    $("liveDot").style.background = "var(--ok)";
    renderOverview(d);
  } catch {
    $("liveDot").style.background = "var(--err)";
  }
}

function buildNodeCardShell(n) {
  const card = document.createElement("div");
  card.className = "card node-card";
  card.dataset.nodeId = n.node_id;
  const nid = esc(n.node_id);
  card.innerHTML = `
    <div class="node-head">
      <div class="node-title-wrap">
        <div class="node-title" data-f="name"></div>
        <div class="node-gpu-sub" data-f="gpu"></div>
      </div>
      <span class="state-badge" data-f="badge"></span>
    </div>
    <div class="muted" style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px">
      <span data-f="power"></span>
      <span data-f="stats"></span>
    </div>
    <div class="tag-list hidden" data-f="reasons"></div>
    <div class="metric-row">
      <div class="metric-head"><span>GPU 利用率</span><span data-f="gpuTxt"></span></div>
      <div class="bar" data-f="gpuBar"><div style="width:0%"></div></div>
    </div>
    <div class="metric-row">
      <div class="metric-head"><span data-f="vramLbl">显存 / 模型常驻</span><span data-f="vramTxt"></span></div>
      <div class="bar" data-f="vramBar"><div style="width:0%"></div></div>
    </div>
    <div class="metric-row">
      <div class="metric-head"><span data-f="ramLbl">系统内存 RAM</span><span data-f="ramTxt"></span></div>
      <div class="bar" data-f="ramBar"><div style="width:0%"></div></div>
    </div>
    <div class="policy-chips" data-f="chips"></div>
    <div class="btn-row node-actions">
      <button class="btn btn-pri" onclick="nodeCmd('${nid}','wake')">⚡ 预热唤醒</button>
      <button class="btn" onclick="nodeCmd('${nid}','unload')">💤 卸载显存</button>
      <button class="btn" data-f="pauseBtn"></button>
      <button class="btn" onclick="openNodeModal('${nid}')">⚙ 调度与退避策略</button>
    </div>`;
  return card;
}

function updateNodeCardInPlace(card, n) {
  const q = (f) => card.querySelector(`[data-f="${f}"]`);
  const t = n.telemetry || {};
  const bp = n.backoff_policy || {};
  const ramPct = t.ram_total_mb ? Math.min(100, Math.round((t.ram_used_mb / t.ram_total_mb) * 100)) : 0;
  const vramTotal = t.vram_total_mb || t.ram_total_mb || 0;
  const vramUsed = t.vram_used_mb != null ? t.vram_used_mb : (t.engine_rss_mb || 0);
  const vramPct = vramTotal ? Math.min(100, Math.round((vramUsed / vramTotal) * 100)) : 0;
  const gpuPct = Math.round(t.gpu_util_percent || 0);
  const cpuPct = Math.round(t.cpu_percent || 0);

  q("name").textContent = n.name;
  q("gpu").textContent = n.gpu_name;
  q("gpu").title = n.gpu_name;

  const [bCls, bTxt] = STATE_MAP[n.engine_state] || ["st-offline", n.engine_state];
  const badge = q("badge");
  badge.className = `state-badge ${bCls}`;
  badge.textContent = bTxt;

  const battText = t.has_battery
    ? (t.on_battery ? `🔋 电池 (${t.battery_percent ?? "?"}%)` : `🔌 交流电源 (${t.battery_percent ?? 100}%)`)
    : "🔌 桌面/虚拟机直供电";
  q("power").textContent = `${battText} · 权重 ${n.priority ?? 80}`;
  q("stats").textContent = `并发 ${n.active_requests || 0}/${n.max_concurrency || 2} · 累计 ${n.total_requests || 0} 次 · ${n.last_tps || 0} t/s`;

  const reasonsEl = q("reasons");
  const reasons = n.backoff_reasons || [];
  if (reasons.length) {
    reasonsEl.classList.remove("hidden");
    reasonsEl.innerHTML = reasons.map((r) => `<span class="tag-warn">⚠️ ${esc(r)}</span>`).join("");
  } else {
    reasonsEl.classList.add("hidden");
    reasonsEl.innerHTML = "";
  }

  q("gpuTxt").textContent = `${gpuPct}%${t.idle_seconds ? ` · 空闲 ${Math.round(t.idle_seconds)}s` : ""}`;
  const gpuBar = q("gpuBar");
  gpuBar.classList.toggle("warn", gpuPct > (bp.max_gpu_util_pct || 80));
  gpuBar.firstElementChild.style.width = `${gpuPct}%`;

  q("vramLbl").textContent = `显存 / 模型常驻 (${t.vram_total_mb ? "VRAM" : "Unified"})`;
  q("vramTxt").textContent = `${Math.round(vramUsed)} / ${Math.round(vramTotal)} MB (引擎 ${Math.round(t.engine_rss_mb || 0)} MB)`;
  const vramBar = q("vramBar");
  vramBar.classList.toggle("warn", vramPct > 85);
  vramBar.firstElementChild.style.width = `${vramPct}%`;

  q("ramLbl").textContent = `系统内存 RAM · CPU ${cpuPct}%`;
  q("ramTxt").textContent = `剩余 ${Math.round(t.ram_free_mb || 0)} / ${Math.round(t.ram_total_mb || 0)} MB`;
  const ramBar = q("ramBar");
  ramBar.classList.toggle("warn", ramPct > 88);
  ramBar.firstElementChild.style.width = `${ramPct}%`;

  const chips = [
    bp.enabled === false ? "退避已关闭" : `RAM≥${bp.min_free_ram_mb || 2400}MB`,
    ...(t.vram_total_mb ? [`VRAM≥${bp.min_free_vram_mb || 2200}MB`] : []),
    `GPU≤${bp.max_gpu_util_pct || 80}% (${bp.trigger_seconds || 9}s/${bp.recover_seconds || 15}s)`,
    `空闲 ${n.idle_unload_sec || 600}s 卸载`,
    ...(t.has_battery ? [bp.allow_on_battery ? "电池允许接单" : "电池自动退避"] : [])
  ];
  q("chips").innerHTML = chips.map((c) => `<span class="chip">${esc(c)}</span>`).join("");

  const pBtn = q("pauseBtn");
  if (n.paused) {
    pBtn.className = "btn";
    pBtn.textContent = "▶ 恢复接单";
    pBtn.onclick = () => nodeCmd(n.node_id, "resume");
  } else {
    pBtn.className = "btn btn-danger";
    pBtn.textContent = "⏸ 暂停接单";
    pBtn.onclick = () => nodeCmd(n.node_id, "pause");
  }
}

function renderOverview(d) {
  if (d.app_title) {
    $("appTitle").textContent = d.app_title;
    document.title = `${d.app_title} · Hy-MT2-1.8B`;
  }
  const online = d.nodes.filter((n) => n.online).length;
  const hot = d.nodes.filter((n) => n.online && n.engine_state === "hot").length;
  $("kpiNodes").textContent = `${online} 在线 / ${hot} 热备`;
  const namesFull = d.nodes.length ? d.nodes.map((n) => n.name).join(" · ") : "点击右上角「接入新节点」添加 GPU";
  $("kpiNodesSub").textContent = namesFull;
  $("kpiNodesSub").title = namesFull;
  $("kpiReqs").textContent = d.stats_24h.requests;
  $("kpiTokens").textContent = `输出 ${d.stats_24h.tokens_out} tokens`;
  $("kpiLat").textContent = `${d.stats_24h.avg_latency_ms} ms`;
  $("kpiCache").textContent = `${d.stats_24h.cache_hit_rate}%`;
  $("kpiCacheEntries").textContent = `已缓存 ${d.stats_24h.cache_entries} 条`;
  const activeQ = (d.queue_summary.queued || 0) + (d.queue_summary.running || 0);
  $("kpiQueue").textContent = `${activeQ} 活跃`;
  $("kpiQueueDone").textContent = `已完成 ${d.queue_summary.completed || 0} 个任务`;

  // Zero-jitter in-place node card rendering
  const grid = $("nodesGrid");
  const nodeKey = d.nodes.map((n) => n.node_id).join("|");
  if (!d.nodes.length) {
    if (renderedNodeKey !== "__empty__") {
      renderedNodeKey = "__empty__";
      grid.innerHTML = `<div class="card"><h3>等待 GPU 节点接入</h3><p class="muted">点击右上角「+ 接入新节点」生成配置，在 Mac 或 Windows 运行托盘节点后将自动注册上线。</p></div>`;
    }
  } else {
    if (renderedNodeKey !== nodeKey) {
      renderedNodeKey = nodeKey;
      grid.innerHTML = "";
      for (const n of d.nodes) grid.appendChild(buildNodeCardShell(n));
    }
    for (const n of d.nodes) {
      const card = grid.querySelector(`.node-card[data-node-id="${CSS.escape(n.node_id)}"]`);
      if (card) updateNodeCardInPlace(card, n);
    }
  }

  const fb = d.fallback;
  $("fallbackCard").innerHTML = `
    <h3>
      <span>🛡️ 中枢内置 CPU 同步兜底引擎 (${esc(fb.engine)})</span>
      ${stateBadgeHtml(fb.available ? fb.state : "offline")}
    </h3>
    <div class="muted">${
      fb.available
        ? `当所有 GPU 节点离线或触发资源/电池退避时，同步翻译请求${fb.enabled ? "<b>自动无缝降级至此内置 Rust NMT 引擎</b>" : "返回 503 等待提示"}（空闲 ${fb.idle_unload_sec}s 自动退出进程，已兜底 ${fb.total_requests} 次）。`
        : "未检测到内置 LinguaSpark 模型文件（/app/models 或 /data/models），当前仅使用 GPU 集群节点。"
    }</div>
    ${fb.available ? `<div class="btn-row"><button class="btn" onclick="fallbackCmd('wake')">预热 CPU 引擎</button><button class="btn" onclick="fallbackCmd('unload')">立即休眠释放</button></div>` : ""}`;

  if (!settingsLoaded && d.settings) {
    settingsLoaded = true;
    $("cfgMode").value = d.settings.default_mode || "dev";
    $("cfgIdleSec").value = d.settings.node_idle_unload_sec || 600;
    $("cfgColdTimeout").value = d.settings.cold_start_timeout_sec || 90;
    $("cfgFbIdleSec").value = d.settings.cpu_fallback_idle_sec || 300;
    $("cfgCache").checked = !!d.settings.cache_enabled;
    $("cfgFallback").checked = !!d.settings.cpu_fallback_enabled;
    $("cfgAlias").checked = !!d.settings.allow_model_alias;
    $("cfgDevPrompt").value = d.settings.dev_prompt || "";
  }

  $("logsTable").innerHTML = (d.recent_logs || []).map((l) => `
    <tr>
      <td>${fmtTime(l.ts)}</td>
      <td><code>${esc(l.endpoint)}</code></td>
      <td>${esc(l.backend)}</td>
      <td>${l.latency_ms} ms</td>
      <td>${l.cache_hit ? "✅ 命中" : "-"}</td>
    </tr>`).join("");
}

// Node Control & Backoff Policy Modal
async function nodeCmd(nodeId, action) {
  const r = await fetch(`/api/admin/nodes/${encodeURIComponent(nodeId)}/control`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action })
  });
  const j = await r.json().catch(() => ({}));
  toast(r.ok ? `已下发指令: ${action}` : (j.detail || "操作失败"));
  setTimeout(fetchOverview, 450);
}

function openNodeModal(nodeId) {
  const node = (latestOverview?.nodes || []).find((n) => n.node_id === nodeId);
  if (!node) return;
  const bp = node.backoff_policy || {};
  $("nmTitle").textContent = `节点调度与退避策略 · ${node.name}`;
  $("nmNodeId").value = node.node_id;
  $("nmPrio").value = node.priority ?? 80;
  $("nmIdle").value = node.idle_unload_sec ?? 600;
  $("nmBpEnabled").checked = bp.enabled !== false;
  $("nmBpUnload").checked = bp.unload_on_backoff !== false;
  $("nmBpBattery").checked = !!bp.allow_on_battery;
  $("nmRamMin").value = bp.min_free_ram_mb ?? 2400;
  $("nmVramMin").value = bp.min_free_vram_mb ?? 2200;
  $("nmGpuMax").value = bp.max_gpu_util_pct ?? 80;
  $("nmCpuMax").value = bp.max_cpu_util_pct ?? 85;
  $("nmTrigSec").value = bp.trigger_seconds ?? 9;
  $("nmRecSec").value = bp.recover_seconds ?? 15;
  $("nodeModal").classList.remove("hidden");
}

function closeModal(id) {
  $(id).classList.add("hidden");
}

async function saveNodeModal() {
  const nodeId = $("nmNodeId").value;
  const params = {
    priority: parseInt($("nmPrio").value || "80", 10),
    idle_unload_sec: parseInt($("nmIdle").value || "600", 10),
    backoff_policy: {
      enabled: $("nmBpEnabled").checked,
      unload_on_backoff: $("nmBpUnload").checked,
      allow_on_battery: $("nmBpBattery").checked,
      min_free_ram_mb: parseInt($("nmRamMin").value || "2400", 10),
      min_free_vram_mb: parseInt($("nmVramMin").value || "2200", 10),
      max_gpu_util_pct: parseInt($("nmGpuMax").value || "80", 10),
      max_cpu_util_pct: parseInt($("nmCpuMax").value || "85", 10),
      trigger_seconds: parseInt($("nmTrigSec").value || "9", 10),
      recover_seconds: parseInt($("nmRecSec").value || "15", 10)
    }
  };
  const r = await fetch(`/api/admin/nodes/${encodeURIComponent(nodeId)}/control`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: "update_config", params })
  });
  if (r.ok) {
    closeModal("nodeModal");
    toast("节点调度与退避策略已实时同步生效");
    fetchOverview();
  } else {
    toast("保存失败");
  }
}

// Join New Node Wizard
async function openJoinModal() {
  showJoinTokenPlain = false;
  $("jmMaskBtn").textContent = "显示完整 Token";
  if (!revealedNodeToken) {
    const r = await fetch("/api/admin/node-token/reveal", { method: "POST" });
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.node_token) revealedNodeToken = j.node_token;
  }
  refreshJoinConfig();
  $("joinModal").classList.remove("hidden");
}

function toggleJoinTokenMask() {
  showJoinTokenPlain = !showJoinTokenPlain;
  $("jmMaskBtn").textContent = showJoinTokenPlain ? "隐藏 Token" : "显示完整 Token";
  refreshJoinConfig();
}

function buildJoinConfigObj(maskToken = false) {
  const plat = $("jmPlatform").value;
  const nodeId = ($("jmNodeId").value || (plat === "mac" ? "mac-node-1" : "win-node-1")).trim();
  const wsProto = location.protocol === "https:" ? "wss:" : "ws:";
  const tok = revealedNodeToken || "REPLACE_WITH_NODE_TOKEN";
  const shownTok = maskToken && tok.length > 14 ? `${tok.slice(0, 10)}••••••••${tok.slice(-4)}` : tok;
  return {
    node_id: nodeId,
    name: plat === "mac" ? "Mac Apple Silicon (Metal)" : "Windows NVIDIA GPU (CUDA)",
    platform: plat === "mac" ? "macos-arm64-metal" : "win-x64-cuda12.4",
    gpu_name: plat === "mac" ? "Apple Silicon GPU (Metal)" : "NVIDIA CUDA GPU",
    default_priority: plat === "win" ? 100 : 80,
    max_concurrency: plat === "win" ? 4 : 2,
    ctx_per_slot: 4096,
    hub_ws_urls: [`${wsProto}//${location.host}/api/node/ws`],
    node_token: shownTok,
    web_admin_url: location.origin + "/",
    local_port: 18981,
    idle_unload_sec: 600,
    paused: false,
    auto_download: true,
    backoff_policy: {
      enabled: true,
      allow_on_battery: plat === "win",
      min_free_ram_mb: 2400,
      min_free_vram_mb: 2200,
      max_gpu_util_pct: 80,
      max_cpu_util_pct: 85,
      trigger_seconds: 9,
      recover_seconds: 15,
      unload_on_backoff: true
    }
  };
}

function refreshJoinConfig() {
  $("jmConfigOut").textContent = JSON.stringify(buildJoinConfigObj(!showJoinTokenPlain), null, 2);
}

async function copyJoinConfig() {
  await navigator.clipboard.writeText(JSON.stringify(buildJoinConfigObj(false), null, 2) + "\n");
  toast("完整 config.json（含真实 Token）已复制");
}

function downloadJoinConfig() {
  const blob = new Blob([JSON.stringify(buildJoinConfigObj(false), null, 2) + "\n"], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "config.json";
  a.click();
  URL.revokeObjectURL(a.href);
  toast("已导出 config.json");
}

async function fallbackCmd(action) {
  const r = await fetch("/api/admin/fallback/control", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action })
  });
  toast(r.ok ? "CPU 兜底引擎状态已更新" : "操作失败");
  fetchOverview();
}

// Playground
async function runPlayground() {
  const proto = $("pgProto").value;
  const mode = $("pgMode").value;
  const target = $("pgTarget").value;
  const text = $("pgInput").value;
  const out = $("pgOutput");
  const meta = $("pgMeta");
  const btn = $("pgRunBtn");
  btn.disabled = true;
  out.textContent = "";
  meta.textContent = "执行中（冷启动休眠节点将自动唤醒）...";
  const t0 = performance.now();

  try {
    if (proto === "openai_stream") {
      const model = mode === "dev" ? "hy-mt2-dev" : "hy-mt2-general";
      const r = await fetch("/v1/chat/completions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model, stream: true, messages: [{ role: "user", content: text }] })
      });
      if (!r.ok) { out.textContent = await r.text(); return; }
      const reader = r.body.getReader();
      const dec = new TextDecoder();
      let buf = "", backend = "-", ttft = null;
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const lines = buf.split("\n");
        buf = lines.pop();
        for (const line of lines) {
          if (!line.startsWith("data: ")) continue;
          const payload = line.slice(6).trim();
          if (payload === "[DONE]") break;
          const j = JSON.parse(payload);
          if (j.system_fingerprint) backend = j.system_fingerprint;
          const delta = j.choices?.[0]?.delta?.content || "";
          if (delta) {
            if (ttft === null) ttft = Math.round(performance.now() - t0);
            out.textContent += delta;
          }
        }
      }
      const total = Math.round(performance.now() - t0);
      meta.textContent = `节点: ${backend} · 首字 TTFT: ${ttft ?? total} ms · 总耗时: ${total} ms`;
    } else if (proto === "translate") {
      const r = await fetch("/translate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ to: target, mode, text })
      });
      const j = await r.json();
      out.textContent = j.result || JSON.stringify(j, null, 2);
      meta.textContent = `节点: ${j.backend || "-"} · 总耗时: ${Math.round(performance.now() - t0)} ms`;
    } else {
      const model = mode === "dev" ? "hy-mt2-dev" : "hy-mt2-general";
      const r = await fetch("/v1/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model, max_tokens: 1024, messages: [{ role: "user", content: text }] })
      });
      const j = await r.json();
      out.textContent = j.content?.[0]?.text || JSON.stringify(j, null, 2);
      meta.textContent = `节点: ${r.headers.get("X-Translation-Backend") || "-"} · 总耗时: ${Math.round(performance.now() - t0)} ms`;
    }
    fetchOverview();
  } catch (e) {
    out.textContent = "请求异常: " + e;
  } finally {
    btn.disabled = false;
  }
}

// Async Queue
async function submitAsyncJob() {
  const lines = $("asyncInput").value.split("\n").map((s) => s.trim()).filter(Boolean);
  if (!lines.length) { toast("请至少输入一行待翻译文本"); return; }
  const r = await fetch("/v1/async/translations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ texts: lines, to: "zh", mode: "dev", allow_fallback: $("asyncAllowFb").checked })
  });
  const j = await r.json();
  if (r.ok) {
    toast(`已入队: ${j.job_id} (${j.total_items} 条)`);
    $("asyncInput").value = "";
    loadJobs();
  } else {
    toast(j.detail || "提交失败");
  }
}

async function loadJobs() {
  const r = await fetch("/v1/async/jobs");
  if (!r.ok) return;
  const d = await r.json();
  $("jobsTable").innerHTML = (d.jobs || []).map((j) => `
    <tr>
      <td><code>${esc(j.job_id)}</code></td>
      <td>${esc(j.status)}</td>
      <td>${j.completed_items} / ${j.total_items}</td>
      <td>${esc(j.backend_used || "-")}</td>
      <td>${fmtTime(j.created_at)}</td>
      <td>
        <button class="btn-xs" onclick="viewJob('${esc(j.job_id)}')">结果</button>
        ${j.status === "queued" || j.status === "running" ? `<button class="btn-xs btn-xs-danger" onclick="cancelJob('${esc(j.job_id)}')">取消</button>` : ""}
      </td>
    </tr>`).join("");
}

async function viewJob(jobId) {
  const r = await fetch(`/v1/async/jobs/${encodeURIComponent(jobId)}`);
  const box = $("jobDetailBox");
  box.classList.remove("hidden");
  box.textContent = JSON.stringify(await r.json(), null, 2);
}

async function cancelJob(jobId) {
  await fetch(`/v1/async/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
  toast("已取消任务");
  loadJobs();
}

// API Keys
async function loadKeys() {
  const r = await fetch("/api/admin/keys");
  if (!r.ok) return;
  const d = await r.json();
  $("keysTable").innerHTML = (d.keys || []).map((k) => `
    <tr>
      <td>${esc(k.name)}</td>
      <td><code>${esc(k.key_preview)}</code></td>
      <td>${k.enabled ? "🟢 启用" : "🔴 禁用"}</td>
      <td>${k.rpm_limit}</td>
      <td>${k.total_requests}</td>
      <td>${k.total_tokens}</td>
      <td>${fmtTime(k.last_used_at)}</td>
      <td style="display:flex;gap:6px;flex-wrap:wrap">
        <button class="btn-xs" onclick="copyKey('${esc(k.id)}')">复制 Key</button>
        <button class="btn-xs" onclick="toggleKey('${esc(k.id)}', ${!k.enabled})">${k.enabled ? "禁用" : "启用"}</button>
        ${k.id !== "key_primary" ? `<button class="btn-xs btn-xs-danger" onclick="deleteKey('${esc(k.id)}')">删除</button>` : ""}
      </td>
    </tr>`).join("");
}

async function createKey() {
  const name = $("newKeyName").value.trim() || "新建密钥";
  const rpm = parseInt($("newKeyRpm").value || "240", 10);
  const r = await fetch("/api/admin/keys", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, rpm_limit: rpm })
  });
  const j = await r.json();
  if (r.ok) {
    const b = $("createdKeyBanner");
    b.classList.remove("hidden");
    b.innerHTML = `✅ 已创建密钥 <b>${esc(j.name)}</b>：<code>${esc(j.key)}</code> <button class="btn-xs" style="margin-left:8px" onclick="navigator.clipboard.writeText('${esc(j.key)}');toast('已复制')">复制</button>`;
    loadKeys();
  }
}

async function copyKey(id) {
  const r = await fetch(`/api/admin/keys/${encodeURIComponent(id)}/reveal`, { method: "POST" });
  const j = await r.json();
  if (r.ok && j.key) {
    await navigator.clipboard.writeText(j.key);
    toast("完整 API Key 已复制到剪贴板");
  }
}

async function toggleKey(id, enabled) {
  await fetch(`/api/admin/keys/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled })
  });
  loadKeys();
}

async function deleteKey(id) {
  if (!confirm("确定永久删除此 API 密钥？")) return;
  await fetch(`/api/admin/keys/${encodeURIComponent(id)}`, { method: "DELETE" });
  loadKeys();
}

async function saveSettings() {
  const payload = {
    default_mode: $("cfgMode").value,
    node_idle_unload_sec: parseInt($("cfgIdleSec").value || "600", 10),
    cold_start_timeout_sec: parseInt($("cfgColdTimeout").value || "90", 10),
    cpu_fallback_idle_sec: parseInt($("cfgFbIdleSec").value || "300", 10),
    cache_enabled: $("cfgCache").checked,
    cpu_fallback_enabled: $("cfgFallback").checked,
    allow_model_alias: $("cfgAlias").checked,
    dev_prompt: $("cfgDevPrompt").value
  };
  const r = await fetch("/api/admin/settings", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload)
  });
  toast(r.ok ? "全局策略已保存" : "保存失败");
}

async function clearCache() {
  const r = await fetch("/api/admin/cache/clear", { method: "POST" });
  const j = await r.json();
  toast(`已清空 ${j.deleted || 0} 条缓存`);
  fetchOverview();
}

async function logout() {
  await fetch("/api/auth/logout", { method: "POST" });
  location.href = "/login";
}

initSnippets();
fetchOverview();
setInterval(fetchOverview, 3000);

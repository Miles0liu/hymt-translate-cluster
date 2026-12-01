# Hy-MT2 Translate Cluster

轻量、极速、支持 **Windows (CUDA) + macOS (Apple Silicon Metal)** 分布式 GPU 算力协同的本地大模型翻译中枢，基于腾讯混元 **`Hy-MT2-1.8B (Q4_K_M)`**。

- **多协议大模型与翻译插件网关**：原生兼容 OpenAI (`/v1/chat/completions` 流式/非流式)、Anthropic Claude (`/v1/messages`)、沉浸式翻译 (`/imme`)、MTranServer (`/translate`)、DeepLX (`/deeplx`, `/v2/translate`) 以及持久化异步批量队列 (`/v1/async/translations`)。
- **零显存冷启动 & 空闲自动释放**：GPU 节点开机登录仅驻留极轻量托盘进程（显存 **0 MB**）；请求到达时按需冷启动 `llama-server`（锁定 `--cache-ram 0` 防内存膨胀），空闲超时自动退出释放全部 VRAM / Metal 内存。
- **Web 实时可配的多维退避机制**：支持电池供电退避、剩余 RAM / VRAM 阈值、外部 GPU / CPU 持续高负载退避（含触发时长与回落防抖迟滞），并在退避时自动让渡显存给游戏或训练任务。
- **内置 CPU 同步兜底 + 异步队列**：当所有 GPU 节点离线或退避时，同步接口可自动降级至 Hub 内置的纯 Rust `LinguaSpark` 引擎（带代码标识符占位保护）；异步任务则默认在 SQLite 队列等待 GPU 恢复后高质量完成。
- **开箱即用的双端系统托盘客户端**：GitHub Release 提供独立 **macOS `.app`（菜单栏原生托盘，无 Dock 图标）** 与 **Windows 无黑窗 `.exe`（系统托盘）**，首次运行自动下载对应平台 `llama-server` 与 `Hy-MT2-1.8B-Q4_K_M.gguf`，支持托盘一键开关「开机自启动」。

---

## 架构总览

```mermaid
flowchart LR
    Client["OpenAI / Claude / 沉浸式翻译 / Bob / 异步客户端"] -->|HTTPS + API Key| Hub["Hub 控制中枢 (Docker / FastAPI)"]
    Hub -->|SQLite 缓存 & 异步队列| DB[("translate.db")]
    Hub -->|可选同步兜底| CPU["内置 LinguaSpark CPU (懒加载)"]
    Win["Windows GPU 节点<br/>CUDA 12.4 + 系统托盘"] <-->|Outbound WebSocket| Hub
    Mac["macOS GPU 节点<br/>Apple Metal + 菜单栏托盘"] <-->|Outbound WebSocket| Hub
```

> 节点采用 **主动出站 WebSocket** 接入中枢，无需在 Mac / Windows 上开放入站防火墙端口，并支持配置多个中枢地址（如局域网 -> Tailscale -> 公网 HTTPS）自动故障切换。

---

## 1. 快速部署中枢 (Docker Compose)

```bash
git clone https://github.com/<your-username>/hymt-translate-cluster.git
cd hymt-translate-cluster
cp .env.example .env
# 编辑 .env 设置 ADMIN_PASSWORD（或按需配置 OIDC SSO）
docker compose up -d --build
```

启动后访问 `http://<server-ip>:9189` 登录 Web 控制台：
1. 在 **「API 密钥」** 页面复制或新建 `sk-mt-...` 密钥供客户端调用。
2. 点击右上角 **「+ 接入新节点」**，选择 macOS 或 Windows，一键导出节点 `config.json`。

---

## 2. 安装 Windows / macOS GPU 托盘节点 (Release)

前往本仓库 **GitHub Releases** 下载对应平台的独立压缩包（单包约 25–40 MB，无需预装 Python）：

### macOS (Apple Silicon Metal)
1. 下载 `HyMTNode-macos-arm64.zip` 并解压，将 `HyMTNode.app` 移至「应用程序」或任意目录。
2. 将从 Web 控制台导出的 `config.json` 放到 `HyMTNode.app` 同级目录（或 `~/Library/Application Support/HyMTNode/config.json`）。
3. 双击运行 `HyMTNode.app`，顶部菜单栏出现 `💤译` 图标；可在菜单中勾选 **「登录时开机自启动」**。

### Windows (NVIDIA CUDA 12.4 / Vulkan)
1. 下载 `HyMTNode-windows-x64.zip` 并解压至任意目录（如 `C:\Tools\HyMTNode`）。
2. 将从 Web 控制台导出的 `config.json` 放到 `HyMTNode.exe` 同级目录。
3. 双击运行 `HyMTNode.exe`（无控制台黑窗），右下角系统托盘出现节点图标；右键菜单可勾选 **「登录时开机自启动」**。

> **首次自动引导**：首次唤醒或收到翻译请求时，客户端会自动从 `llama.cpp` Release 下载对应平台二进制（NVIDIA 显卡自动选择 CUDA 12.4，macOS 自动选择 Metal），并从 HuggingFace / `hf-mirror.com` / ModelScope 自动拉取 `Hy-MT2-1.8B-Q4_K_M.gguf`（1.08 GB）。如已有本地文件，也可直接在 `config.json` 中指定 `llama_bin` 与 `model_path`。

---

## 3. 可配置的退避机制说明

在 Web 控制台任意节点卡片点击 **「⚙ 调度与退避策略」**，参数实时下发并持久化至节点本地：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `enabled` | `true` | 是否开启自动资源与电源退避保护 |
| `unload_on_backoff` | `true` | 触发退避且无在途请求时，立即卸载 `llama-server` 释放显存 |
| `allow_on_battery` | Mac `false` / Win `true` | 笔记本拔掉电源使用电池时是否允许继续接单 |
| `min_free_ram_mb` | `2400` MB | 低于该剩余系统内存触发退避（热态采用 55% 迟滞缓冲防抖） |
| `min_free_vram_mb` | `2200` MB | 独显剩余显存下限（热态采用 55% 迟滞缓冲防抖） |
| `max_gpu_util_pct` | `80` % | 外部进程持续占用 GPU 超过该阈值触发退避 |
| `max_cpu_util_pct` | `85` % | 外部进程持续占用 CPU 超过该阈值触发退避 |
| `trigger_seconds` | `9` s | 外部高负载需连续持续该时长才触发退避，避免瞬时峰值误触发 |
| `recover_seconds` | `15` s | 负载回落至阈值 75% 以下并持续该时长才恢复接单 |

---

## 4. API 调用示例

### OpenAI 兼容（流式 / 非流式）
```bash
curl http://<hub-host>:9189/v1/chat/completions \
  -H "Authorization: Bearer sk-mt-..." \
  -H "Content-Type: application/json" \
  -d '{
    "model": "hy-mt2-dev",
    "stream": true,
    "messages": [{"role": "user", "content": "Run `cargo test` before committing `src/main.rs`."}]
  }'
```

### Anthropic Claude 兼容
```bash
curl http://<hub-host>:9189/v1/messages \
  -H "x-api-key: sk-mt-..." \
  -H "Content-Type: application/json" \
  -d '{
    "model": "hy-mt2-dev",
    "max_tokens": 512,
    "messages": [{"role": "user", "content": "GPU memory residency drops to 0 MB when idle."}]
  }'
```

### 翻译插件与异步批量队列
- **沉浸式翻译 (Immersive Translate)**：`POST /imme?token=<API_KEY>`
- **简洁 JSON / MTranServer 兼容**：`POST /translate` (`{"to": "zh", "text": "..."}`)
- **DeepLX / DeepL v2**：`POST /deeplx` · `POST /v2/translate`
- **异步批量队列**：`POST /v1/async/translations` -> `GET /v1/async/jobs/{job_id}`

---

## 5. 发布新版本 (GitHub Actions Release)

推送带 `v` 前缀的标签即可自动触发 GitHub Actions 矩阵构建并发布 macOS + Windows 托盘节点：

```bash
git tag v1.1.0
git push origin v1.1.0
```

## License

[MIT](./LICENSE)

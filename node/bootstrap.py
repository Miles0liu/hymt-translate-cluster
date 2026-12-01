"""First-run auto-bootstrapper for llama-server + Hy-MT2-1.8B GGUF, and OS auto-start helper."""
import json
import logging
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
from typing import Callable
import zipfile

import httpx

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"
NO_WINDOW = 0x08000000 if IS_WIN else 0

DEFAULT_MODEL_FILENAME = "Hy-MT2-1.8B-Q4_K_M.gguf"
DEFAULT_MODEL_URLS = [
    "https://huggingface.co/tencent/Hy-MT2-1.8B-GGUF/resolve/main/Hy-MT2-1.8B-Q4_K_M.gguf",
    "https://hf-mirror.com/tencent/Hy-MT2-1.8B-GGUF/resolve/main/Hy-MT2-1.8B-Q4_K_M.gguf",
    "https://modelscope.cn/models/Tencent-Hunyuan/Hy-MT2-1.8B-GGUF/resolve/master/Hy-MT2-1.8B-Q4_K_M.gguf",
]
LLAMA_RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest"


def default_data_dir() -> Path:
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        # On macOS .app bundle, executable is in MyApp.app/Contents/MacOS/HyMTNode
        if IS_MAC and exe_dir.name == "MacOS" and exe_dir.parent.name == "Contents":
            bundle_parent = exe_dir.parent.parent.parent
            if (bundle_parent / "config.json").exists():
                return bundle_parent
        elif (exe_dir / "config.json").exists():
            return exe_dir

    if IS_MAC:
        return Path.home() / "Library" / "Application Support" / "HyMTNode"
    if IS_WIN:
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "HyMTNode"
    return Path.home() / ".local" / "share" / "hymt-node"


def detect_platform_defaults() -> tuple[str, str, int]:
    """Return (platform_tag, gpu_name, default_priority)."""
    if IS_MAC:
        arch = platform.machine().lower()
        chip = "Apple Silicon GPU (Metal)" if arch == "arm64" else f"macOS {arch}"
        try:
            out = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True, timeout=2).strip()
            if out:
                chip = f"{out} (Metal)"
        except Exception:
            pass
        return f"macos-{arch}-metal", chip, 80

    if IS_WIN:
        try:
            r = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=NO_WINDOW,
            )
            if r.returncode == 0 and r.stdout.strip():
                gpu = r.stdout.strip().splitlines()[0].strip()
                return "win-x64-cuda12.4", f"{gpu} (CUDA)", 100
        except Exception:
            pass
        return "win-x64-vulkan", "Windows GPU/CPU", 70

    return f"{sys.platform}-{platform.machine()}", "Local Compute", 70


def create_starter_config(cfg_path: Path) -> Path:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    plat, gpu, prio = detect_platform_defaults()
    host = platform.node().split(".")[0].lower() or "node"
    cfg = {
        "node_id": f"{'mac' if IS_MAC else 'win'}-{host}",
        "name": f"{platform.node()} ({'Metal' if IS_MAC else 'CUDA'})",
        "platform": plat,
        "gpu_name": gpu,
        "default_priority": prio,
        "max_concurrency": 4 if IS_WIN else 2,
        "ctx_per_slot": 4096,
        "hub_ws_urls": ["ws://127.0.0.1:9189/api/node/ws"],
        "node_token": "REPLACE_WITH_NODE_TOKEN_FROM_HUB",
        "web_admin_url": "http://127.0.0.1:9189/",
        "llama_bin": "",
        "model_path": "",
        "local_port": 18981,
        "idle_unload_sec": 600,
        "paused": False,
        "auto_download": True,
        "backoff_policy": {
            "enabled": True,
            "allow_on_battery": not IS_MAC,
            "min_free_ram_mb": 2400,
            "min_free_vram_mb": 2200,
            "max_gpu_util_pct": 80,
            "max_cpu_util_pct": 85,
            "trigger_seconds": 9,
            "recover_seconds": 15,
            "unload_on_backoff": True,
        },
    }
    cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(cfg_path, 0o600)
    except OSError:
        pass
    return cfg_path


def _download_file(urls: list[str], dest: Path, label: str, progress_cb: Callable[[str], None] | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    last_err: Exception | None = None

    for url in urls:
        try:
            logging.info("Downloading %s from %s", label, url)
            if progress_cb:
                progress_cb(f"下载 {label}...")
            with httpx.Client(timeout=httpx.Timeout(30.0, read=120.0), follow_redirects=True) as client:
                with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("content-length") or 0)
                    done = 0
                    last_pct = -1
                    with tmp.open("wb") as f:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 512):
                            f.write(chunk)
                            done += len(chunk)
                            if total > 0 and progress_cb:
                                pct = int(done * 100 / total)
                                if pct != last_pct and (pct % 2 == 0 or pct == 100):
                                    last_pct = pct
                                    progress_cb(f"下载 {label} ({pct}%)")
            if tmp.stat().st_size < 1024 * 100:
                raise RuntimeError("Downloaded file unexpectedly small")
            tmp.replace(dest)
            return
        except Exception as exc:
            last_err = exc
            logging.warning("Download %s failed from %s: %s", label, url, exc)
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    raise RuntimeError(f"无法下载 {label}: {last_err}")


def _extract_archive(archive: Path, target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    name = archive.name.lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive, "r") as zf:
            zf.extractall(target_dir)
    elif name.endswith(".tar.gz") or name.endswith(".tgz"):
        with tarfile.open(archive, "r:gz") as tf:
            tf.extractall(target_dir)
    else:
        raise RuntimeError(f"Unsupported archive format: {archive.name}")


def _find_llama_server(bin_dir: Path) -> Path | None:
    exe_name = "llama-server.exe" if IS_WIN else "llama-server"
    for p in bin_dir.rglob(exe_name):
        if p.is_file():
            return p
    return None


def _ensure_llama_binary(base_dir: Path, progress_cb: Callable[[str], None] | None = None) -> Path:
    bin_dir = base_dir / "bin"
    existing = _find_llama_server(bin_dir)
    if existing:
        return existing

    if progress_cb:
        progress_cb("查询最新 llama.cpp 运行时...")
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        r = client.get(LLAMA_RELEASES_API, headers={"Accept": "application/vnd.github+json"})
        r.raise_for_status()
        assets = r.json().get("assets") or []

    urls_to_fetch: list[tuple[str, str]] = []
    if IS_MAC:
        arch = "arm64" if platform.machine().lower() == "arm64" else "x64"
        asset = next(
            (a for a in assets if f"macos-{arch}" in a["name"].lower() and (a["name"].endswith(".tar.gz") or a["name"].endswith(".zip"))),
            None,
        )
        if not asset:
            raise RuntimeError(f"未在 llama.cpp Release 中找到 macOS {arch} 预编译包")
        urls_to_fetch.append((asset["name"], asset["browser_download_url"]))
    elif IS_WIN:
        has_nvidia = shutil.which("nvidia-smi") is not None
        if has_nvidia:
            main_a = next((a for a in assets if "win-cuda-12.4-x64.zip" in a["name"].lower() and "cudart" not in a["name"].lower()), None)
            rt_a = next((a for a in assets if "cudart" in a["name"].lower() and "win-cuda-12.4-x64.zip" in a["name"].lower()), None)
            if main_a and rt_a:
                urls_to_fetch.append((main_a["name"], main_a["browser_download_url"]))
                urls_to_fetch.append((rt_a["name"], rt_a["browser_download_url"]))
        if not urls_to_fetch:
            vk_a = next((a for a in assets if "win-vulkan-x64.zip" in a["name"].lower()), None)
            if not vk_a:
                raise RuntimeError("未在 llama.cpp Release 中找到 Windows x64 预编译包")
            urls_to_fetch.append((vk_a["name"], vk_a["browser_download_url"]))
    else:
        raise RuntimeError("Linux 请通过系统包或指定 llama_bin 路径运行")

    for fname, dl_url in urls_to_fetch:
        arc_path = base_dir / fname
        _download_file([dl_url], arc_path, fname, progress_cb)
        if progress_cb:
            progress_cb(f"解压 {fname}...")
        _extract_archive(arc_path, bin_dir)
        try:
            arc_path.unlink()
        except OSError:
            pass

    found = _find_llama_server(bin_dir)
    if not found:
        raise RuntimeError("解压后未找到 llama-server 可执行文件")
    if not IS_WIN:
        os.chmod(found, 0o755)
    return found


def ensure_runtime(
    cfg_path: Path,
    cfg: dict,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[Path, Path]:
    """Ensure llama-server binary and Hy-MT2-1.8B GGUF exist, auto-downloading if enabled."""
    base_dir = cfg_path.parent
    raw_bin = str(cfg.get("llama_bin") or "").strip()
    raw_model = str(cfg.get("model_path") or "").strip()

    llama_bin = Path(raw_bin) if raw_bin else None
    model_path = Path(raw_model) if raw_model else None

    if llama_bin and not llama_bin.exists():
        llama_bin = None
    if model_path and not model_path.exists():
        model_path = None

    if not llama_bin:
        llama_bin = _find_llama_server(base_dir / "bin")
    if not model_path and (base_dir / "models" / DEFAULT_MODEL_FILENAME).exists():
        model_path = base_dir / "models" / DEFAULT_MODEL_FILENAME

    auto_dl = bool(cfg.get("auto_download", True))
    if not llama_bin:
        if not auto_dl:
            raise RuntimeError("未找到 llama-server，且 auto_download 已关闭")
        llama_bin = _ensure_llama_binary(base_dir, progress_cb)

    if not model_path:
        if not auto_dl:
            raise RuntimeError("未找到 Hy-MT2-1.8B GGUF 模型，且 auto_download 已关闭")
        model_path = base_dir / "models" / DEFAULT_MODEL_FILENAME
        urls = list(cfg.get("model_urls") or DEFAULT_MODEL_URLS)
        _download_file(urls, model_path, DEFAULT_MODEL_FILENAME, progress_cb)

    if progress_cb:
        progress_cb("")
    return llama_bin, model_path


# ===================== OS AUTO-START MANAGEMENT =====================

MAC_LAUNCH_LABEL = "io.github.hymt-node"
WIN_RUN_NAME = "HyMTNode"


def _launch_command(cfg_path: Path) -> list[str]:
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).resolve()), "--config", str(cfg_path.resolve())]
    py = Path(sys.executable).resolve()
    if IS_WIN and py.name.lower() == "python.exe":
        pyw = py.with_name("pythonw.exe")
        if pyw.exists():
            py = pyw
    tray_script = Path(__file__).resolve().parent / "tray_app.py"
    return [str(py), str(tray_script), "--config", str(cfg_path.resolve())]


def is_autostart_enabled() -> bool:
    if IS_MAC:
        la = Path.home() / "Library" / "LaunchAgents"
        return (la / f"{MAC_LAUNCH_LABEL}.plist").exists()
    if IS_WIN:
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as k:
                winreg.QueryValueEx(k, WIN_RUN_NAME)
                return True
        except OSError:
            pass
        r = subprocess.run(["schtasks", "/Query", "/TN", WIN_RUN_NAME], capture_output=True, creationflags=NO_WINDOW)
        return r.returncode == 0
    return False


def set_autostart(enabled: bool, cfg_path: Path) -> bool:
    if IS_MAC:
        la = Path.home() / "Library" / "LaunchAgents"
        la.mkdir(parents=True, exist_ok=True)
        plist_path = la / f"{MAC_LAUNCH_LABEL}.plist"
        if not enabled:
            if plist_path.exists():
                subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{MAC_LAUNCH_LABEL}"], capture_output=True)
                plist_path.unlink(missing_ok=True)
            return False

        args_xml = "\n".join(f"        <string>{a}</string>" for a in _launch_command(cfg_path))
        log_dir = cfg_path.parent / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        plist_body = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{MAC_LAUNCH_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
{args_xml}
    </array>
    <key>WorkingDirectory</key>
    <string>{cfg_path.parent}</string>
    <key>ProcessType</key>
    <string>Interactive</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{log_dir / 'launchd.out.log'}</string>
    <key>StandardErrorPath</key>
    <string>{log_dir / 'launchd.err.log'}</string>
</dict>
</plist>
"""
        plist_path.write_text(plist_body, encoding="utf-8")
        return True

    if IS_WIN:
        import winreg  # type: ignore

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                cmd = " ".join(f'"{a}"' for a in _launch_command(cfg_path))
                winreg.SetValueEx(k, "HyMTNode", 0, winreg.REG_SZ, cmd)
                return True
            try:
                winreg.DeleteValue(k, "HyMTNode")
            except FileNotFoundError:
                pass
            return False
    return False

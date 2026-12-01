"""Native System Tray Entrypoint for Hy-MT2 GPU Worker Node (macOS AppKit & Windows pystray)."""
import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import webbrowser

import bootstrap as BS
from worker_core import IS_MAC, IS_WIN, WorkerNodeAgent

STATE_LABELS = {
    "hot": "🟢 热备就绪 (GPU 已加载)",
    "cold": "💤 冷启动待命 (0 MB 显存)",
    "warming": "🟡 正在预热加载...",
    "backoff": "🟠 资源/电源自动退避中",
    "paused": "⏸ 已手动暂停接单",
}

MAC_BAR_TITLES = {
    "hot": "⚡译",
    "cold": "💤译",
    "warming": "⏳译",
    "backoff": "🟠译",
    "paused": "⏸译",
    "offline": "⚠️译",
}

_LOCK_SOCK: socket.socket | None = None


def acquire_single_instance(port: int) -> bool:
    global _LOCK_SOCK
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
        _LOCK_SOCK = sock
        return True
    except OSError:
        sock.close()
        return False


def setup_logging(log_file: Path) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)


def open_path_native(path: Path) -> None:
    try:
        if IS_MAC:
            subprocess.Popen(["open", str(path)])
        elif IS_WIN:
            os.startfile(str(path))  # type: ignore[attr-defined]
    except Exception:
        pass


def format_status_lines(agent: WorkerNodeAgent) -> tuple[str, str, str, str]:
    eff = "paused" if agent.paused else agent.engine_state
    lbl = STATE_LABELS.get(eff, eff)
    if agent.bootstrap_status:
        lbl = f"⬇️ {agent.bootstrap_status}"
    elif agent.active_requests > 0:
        lbl += f" · 推理中({agent.active_requests})"
    l1 = f"{agent.name}: {lbl}"

    if not agent.node_token or agent.node_token.startswith("REPLACE_WITH_"):
        l2 = "⚠️ 请先点击下方「编辑配置文件」填入 node_token"
    elif agent.hub_connected:
        short = agent.current_hub_url.replace("ws://", "").replace("wss://", "").split("/")[0]
        l2 = f"中枢已连接: {short} (累计 {agent.total_requests} 次)"
    else:
        l2 = "中枢连接中断 (自动重连中...)"

    t = agent.telemetry or {}
    gpu = int(t.get("gpu_util_percent", 0))
    free_ram = int(t.get("ram_free_mb", 0))
    if IS_WIN and t.get("vram_total_mb"):
        l3 = f"GPU {gpu}% · 剩余VRAM {int(t.get('vram_free_mb', 0))} MB · 剩余RAM {free_ram} MB"
    else:
        l3 = f"Metal GPU {gpu}% · 引擎常驻 {int(t.get('engine_rss_mb', 0))} MB · 剩余内存 {free_ram} MB"

    if agent.backoff_reasons:
        l4 = "退避原因: " + "; ".join(agent.backoff_reasons)
    elif IS_MAC and t.get("has_battery"):
        l4 = f"电源: {'电池供电' if t.get('on_battery') else '交流电源'} ({t.get('battery_percent', 100)}%)"
    else:
        bp = agent.backoff_policy
        l4 = f"策略: 空闲 {agent.idle_unload_sec}s 卸载 · GPU≤{bp.get('max_gpu_util_pct', 80)}%"
    return l1, l2, l3, l4


def run_macos_appkit_tray(agent: WorkerNodeAgent, cfg_path: Path, log_file: Path) -> None:
    import AppKit  # type: ignore
    import Foundation  # type: ignore
    import objc  # type: ignore

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

    status_item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(AppKit.NSVariableStatusItemLength)
    menu = AppKit.NSMenu.alloc().init()
    menu.setAutoenablesItems_(False)

    info_items = [AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("初始化中...", None, "") for _ in range(4)]
    for it in info_items:
        it.setEnabled_(False)

    class TrayController(Foundation.NSObject):
        def onWake_(self, _s):
            agent.trigger_wake()

        def onUnload_(self, _s):
            agent.trigger_unload()

        def onTogglePause_(self, _s):
            agent.set_paused(not agent.paused)
            self.refreshUI_(None)

        def onToggleBattery_(self, _s):
            agent.set_allow_on_battery(not agent.allow_on_battery)
            self.refreshUI_(None)

        def onToggleAutostart_(self, _s):
            BS.set_autostart(not BS.is_autostart_enabled(), cfg_path)
            self.refreshUI_(None)

        def onOpenWeb_(self, _s):
            webbrowser.open(agent.web_admin_url)

        def onOpenCfg_(self, _s):
            open_path_native(cfg_path)

        def onOpenLog_(self, _s):
            open_path_native(log_file)

        def onQuit_(self, _s):
            agent.stop()
            AppKit.NSApplication.sharedApplication().terminate_(None)

        @objc.python_method
        def _update(self):
            key = "paused" if agent.paused else agent.engine_state
            bar_key = key if agent.hub_connected else "offline"
            title = "⬇️译" if agent.bootstrap_status else (f"🚀译({agent.active_requests})" if agent.active_requests > 0 else MAC_BAR_TITLES.get(bar_key, "⚡译"))
            if (btn := status_item.button()) is not None:
                btn.setTitle_(title)
            for item, text in zip(info_items, format_status_lines(agent)):
                item.setTitle_(text)
            item_pause.setState_(AppKit.NSControlStateValueOn if agent.paused else AppKit.NSControlStateValueOff)
            item_batt.setState_(AppKit.NSControlStateValueOn if agent.allow_on_battery else AppKit.NSControlStateValueOff)
            item_auto.setState_(AppKit.NSControlStateValueOn if BS.is_autostart_enabled() else AppKit.NSControlStateValueOff)

        def refreshUI_(self, _timer):
            try:
                self._update()
            except Exception as exc:
                logging.debug("Tray refresh error: %s", exc)

    ctrl = TrayController.alloc().init()

    def mk(title: str, sel: str, key: str = ""):
        it = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, sel, key)
        it.setTarget_(ctrl)
        return it

    item_pause = mk("⏸ 暂停接收翻译任务", "onTogglePause:")
    item_batt = mk("🔋 允许电池供电时接单", "onToggleBattery:")
    item_auto = mk("🚀 登录时开机自启动", "onToggleAutostart:")

    for it in (
        *info_items,
        AppKit.NSMenuItem.separatorItem(),
        mk("⚡ 立即预热加载模型 (Wake)", "onWake:"),
        mk("💤 立即卸载释放内存 (Unload)", "onUnload:"),
        item_pause,
        item_batt,
        item_auto,
        AppKit.NSMenuItem.separatorItem(),
        mk("🌐 打开 Web 管理后台", "onOpenWeb:"),
        mk("⚙️ 编辑配置文件 (config.json)", "onOpenCfg:"),
        mk("📄 查看本地节点日志", "onOpenLog:"),
        mk("❌ 退出托盘节点", "onQuit:", "q"),
    ):
        menu.addItem_(it)

    status_item.setMenu_(menu)
    ctrl.refreshUI_(None)
    timer = Foundation.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(1.5, ctrl, "refreshUI:", None, True)
    Foundation.NSRunLoop.mainRunLoop().addTimer_forMode_(timer, Foundation.NSRunLoopCommonModes)
    agent.start_background()
    app.run()


def run_windows_pystray(agent: WorkerNodeAgent, cfg_path: Path, log_file: Path) -> None:
    from PIL import Image, ImageDraw
    import pystray

    state_colors = {
        "hot": (16, 185, 129, 255),
        "cold": (56, 189, 248, 255),
        "warming": (245, 158, 11, 255),
        "backoff": (239, 68, 68, 255),
        "paused": (100, 116, 139, 255),
        "offline": (71, 85, 105, 255),
    }

    def render_icon(state: str, connected: bool, busy: bool) -> Image.Image:
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        bg = state_colors.get(state if connected else "offline", state_colors["offline"])
        d.rounded_rectangle([4, 4, 60, 60], radius=14, fill=(15, 23, 42, 245), outline=bg, width=4)
        d.rounded_rectangle([15, 16, 49, 23], radius=3, fill=(241, 245, 249, 255))
        d.rounded_rectangle([28, 16, 36, 48], radius=3, fill=(241, 245, 249, 255))
        dot = (250, 204, 21, 255) if busy else bg
        d.ellipse([41, 41, 57, 57], fill=dot, outline=(15, 23, 42, 255), width=2)
        return img

    def eff_key() -> str:
        return "paused" if agent.paused else agent.engine_state

    icon = pystray.Icon(
        f"hymt_node_{agent.node_id}",
        render_icon(eff_key(), agent.hub_connected, agent.active_requests > 0),
        f"Hy-MT2 翻译节点 ({agent.name})",
        menu=pystray.Menu(
            pystray.MenuItem(lambda _: format_status_lines(agent)[0], None, enabled=False),
            pystray.MenuItem(lambda _: format_status_lines(agent)[1], None, enabled=False),
            pystray.MenuItem(lambda _: format_status_lines(agent)[2], None, enabled=False),
            pystray.MenuItem(lambda _: format_status_lines(agent)[3], None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("⚡ 立即预热加载模型 (Wake)", lambda _i, _m: agent.trigger_wake()),
            pystray.MenuItem("💤 立即卸载释放显存 (Unload)", lambda _i, _m: agent.trigger_unload()),
            pystray.MenuItem("⏸ 暂停接收翻译任务", lambda _i, _m: agent.set_paused(not agent.paused), checked=lambda _m: agent.paused),
            pystray.MenuItem("🚀 登录时开机自启动", lambda _i, _m: BS.set_autostart(not BS.is_autostart_enabled(), cfg_path), checked=lambda _m: BS.is_autostart_enabled()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("🌐 打开 Web 管理后台", lambda _i, _m: webbrowser.open(agent.web_admin_url)),
            pystray.MenuItem("⚙️ 编辑配置文件 (config.json)", lambda _i, _m: open_path_native(cfg_path)),
            pystray.MenuItem("📄 查看本地节点日志", lambda _i, _m: open_path_native(log_file)),
            pystray.MenuItem("❌ 退出托盘节点", lambda i, _m: (agent.stop(), i.stop())),
        ),
    )

    last_sig: tuple | None = None

    def refresh_win():
        nonlocal last_sig
        sig = (eff_key(), agent.hub_connected, agent.active_requests > 0, bool(agent.bootstrap_status))
        if sig == last_sig:
            return
        last_sig = sig
        try:
            icon.icon = render_icon(sig[0], sig[1], sig[2])
            icon.title = f"Hy-MT2 · {agent.bootstrap_status or STATE_LABELS.get(sig[0], sig[0])}"
        except Exception:
            pass

    agent.on_state_change = refresh_win
    agent.start_background()
    icon.run()


def main() -> None:
    parser = argparse.ArgumentParser(description="Hy-MT2-1.8B GPU Worker Node")
    parser.add_argument("--config", default="", help="Path to node config.json (auto-discovered if omitted)")
    parser.add_argument("--headless", action="store_true", help="Run without GUI system tray")
    args = parser.parse_args()

    cfg_path = Path(args.config).resolve() if args.config else (BS.default_data_dir() / "config.json")
    first_run = False
    if not cfg_path.exists():
        BS.create_starter_config(cfg_path)
        first_run = True

    log_path = cfg_path.parent / "logs" / "worker.log"
    setup_logging(log_path)

    # Single-instance guard based on local_port + 100
    cfg_preview = {}
    try:
        cfg_preview = __import__("json").loads(cfg_path.read_text("utf-8"))
    except Exception:
        pass
    lock_port = int(cfg_preview.get("local_port", 18981)) + 100
    if not acquire_single_instance(lock_port):
        logging.info("Another HyMTNode instance is already running (lock port %d); exiting.", lock_port)
        return

    logging.info("Starting Hy-MT2 Node (config=%s, headless=%s)", cfg_path, args.headless)
    if first_run and not args.headless:
        open_path_native(cfg_path)

    agent = WorkerNodeAgent(cfg_path)

    if args.headless:
        stop_ev = False

        def _sig(_s, _f):
            nonlocal stop_ev
            stop_ev = True
            agent.stop()

        signal.signal(signal.SIGINT, _sig)
        signal.signal(signal.SIGTERM, _sig)
        agent.start_background()
        while not stop_ev:
            time.sleep(1.0)
        return

    if IS_MAC:
        run_macos_appkit_tray(agent, cfg_path, log_path)
    else:
        run_windows_pystray(agent, cfg_path, log_path)


if __name__ == "__main__":
    main()

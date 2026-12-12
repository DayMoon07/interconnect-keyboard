"""Windows Tray + Modern Edge App Control Panel + Global Hotkey (Ctrl+Alt+K) for PhoneIMEBridge."""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes as wintypes
import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Optional

import pystray
from PIL import Image, ImageDraw

from server import BridgeConfig, BridgeServer
from win_input import (
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    WM_HOTKEY,
    is_autostart_enabled,
    set_autostart,
)

PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_DIR / "config.json"


def make_tray_icon(state: str) -> Image.Image:
    size = 64
    icon_path = PROJECT_DIR / "assets" / "app_icon.png"
    if icon_path.exists():
        img = Image.open(icon_path).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    else:
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([4, 4, size - 5, size - 5], radius=16, fill=(235, 240, 248, 255))

    # Crisp status badge dot at bottom-right corner
    dot_colors = {
        "CONNECTED": (16, 185, 129, 255),
        "PENDING_PAIR": (245, 158, 11, 255),
        "REJECTED": (239, 68, 68, 255),
    }
    if state in dot_colors:
        draw = ImageDraw.Draw(img)
        r = 10
        cx, cy = size - 13, size - 13
        draw.ellipse([cx - r - 2, cy - r - 2, cx + r + 2, cy + r + 2], fill=(255, 255, 255, 245))
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=dot_colors[state])
    return img


def find_edge_exe() -> Optional[Path]:
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / r"Microsoft\Edge\Application\msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / r"Microsoft\Edge\Application\msedge.exe",
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def open_panel_window(port: int) -> None:
    """Open the modern Light/Dark control panel as a sleek standalone Edge App window."""
    url = f"http://127.0.0.1:{port}/panel"
    edge = find_edge_exe()
    if edge:
        profile_dir = PROJECT_DIR / ".edge-panel-profile"
        profile_dir.mkdir(exist_ok=True)
        try:
            subprocess.Popen(
                [
                    str(edge),
                    f"--app={url}",
                    f"--user-data-dir={profile_dir}",
                    "--window-size=490,770",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return
        except Exception:
            pass
    webbrowser.open(url)


class HotkeyThread(threading.Thread):
    """Registers Ctrl+Alt+K globally via Win32 RegisterHotKey."""

    def __init__(self, on_trigger) -> None:
        super().__init__(daemon=True)
        self.on_trigger = on_trigger
        self._thread_id: Optional[int] = None
        self._stop_flag = False

    def run(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = kernel32.GetCurrentThreadId()
        hotkey_id = 101
        if not user32.RegisterHotKey(None, hotkey_id, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("K")):
            return
        msg = wintypes.MSG()
        try:
            while not self._stop_flag and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and msg.wParam == hotkey_id:
                    try:
                        self.on_trigger()
                    except Exception:
                        pass
        finally:
            user32.UnregisterHotKey(None, hotkey_id)

    def stop(self) -> None:
        self._stop_flag = True
        if self._thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)
            except Exception:
                pass


class BridgeApp:
    def __init__(self) -> None:
        self.config = BridgeConfig(CONFIG_PATH)
        self.loop = asyncio.new_event_loop()
        self.server = BridgeServer(PROJECT_DIR, self.config, on_state_change=self.refresh_tray)
        self.tray_icon: Optional[pystray.Icon] = None
        self.hotkey_thread: Optional[HotkeyThread] = None

    def _run_coro(self, coro) -> None:
        asyncio.run_coroutine_threadsafe(coro, self.loop)

    def refresh_tray(self) -> None:
        if not self.tray_icon:
            return
        labels = {
            "IDLE": "待机中",
            "PENDING_PAIR": "等待手机确认配对",
            "CONNECTED": "已连接",
            "REJECTED": "上次配对已拒绝",
            "DISCONNECTED": "已断开",
        }
        try:
            self.tray_icon.icon = make_tray_icon(self.server.state)
            self.tray_icon.title = f"互联键盘 - {labels.get(self.server.state, '')}"
        except Exception:
            pass

    def action_open_panel(self) -> None:
        open_panel_window(self.config.port)

    def action_request_pair(self) -> None:
        self._run_coro(self.server.request_pairing(reason="电脑主动发起配对请求"))

    def action_disconnect(self) -> None:
        self._run_coro(self.server.disconnect_phone("电脑端已手动断开连接"))

    def action_toggle_tunnel(self) -> None:
        enable = not self.server.is_tunnel_active
        async def _toggle():
            ok, _ = await self.server.toggle_tunnel(enable)
            if ok and enable and self.config.bark_url:
                await self.server.request_pairing(reason="已开启跨网模式，5G可直接连接")
        self._run_coro(_toggle())

    def action_toggle_autostart(self) -> None:
        set_autostart(not is_autostart_enabled(), PROJECT_DIR)

    def action_quit(self) -> None:
        if self.hotkey_thread:
            self.hotkey_thread.stop()
        try:
            fut = asyncio.run_coroutine_threadsafe(self.server.stop(), self.loop)
            fut.result(timeout=3)
        except Exception:
            pass
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:
            pass
        if self.tray_icon:
            self.tray_icon.stop()

    def run(self) -> None:
        started_evt = threading.Event()
        start_error: list[Exception] = []

        def _server_worker():
            asyncio.set_event_loop(self.loop)
            try:
                self.loop.run_until_complete(self.server.start())
            except Exception as exc:
                start_error.append(exc)
            finally:
                started_evt.set()
            if not start_error:
                self.loop.run_forever()

        threading.Thread(target=_server_worker, daemon=True).start()
        started_evt.wait(timeout=5)
        if start_error:
            ctypes.windll.user32.MessageBoxW(
                0, f"无法监听端口 {self.config.port}：\n{start_error[0]}", "启动失败", 0x10
            )
            return

        self.hotkey_thread = HotkeyThread(on_trigger=self.action_request_pair)
        self.hotkey_thread.start()

        show_panel_arg = "--show-panel" in sys.argv
        if self.config.bark_url and self.config.auto_push_on_start:
            self._run_coro(self.server.request_pairing(reason="电脑界面已更新上线"))
            if show_panel_arg:
                self.action_open_panel()
        else:
            self.action_open_panel()

        menu = pystray.Menu(
            pystray.MenuItem("打开控制面板", lambda _i, _m: self.action_open_panel(), default=True),
            pystray.MenuItem("推送配对 / 召唤手机 (Ctrl+Alt+K)", lambda _i, _m: self.action_request_pair()),
            pystray.MenuItem("手动断开手机连接", lambda _i, _m: self.action_disconnect()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "跨网模式 (5G直连)",
                lambda _i, _m: self.action_toggle_tunnel(),
                checked=lambda _item: self.server.is_tunnel_active,
            ),
            pystray.MenuItem(
                "开机自动启动",
                lambda _i, _m: self.action_toggle_autostart(),
                checked=lambda _item: is_autostart_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出程序", lambda _i, _m: self.action_quit()),
        )

        self.tray_icon = pystray.Icon(
            "InterconnectKeyboard",
            make_tray_icon(self.server.state),
            "互联键盘",
            menu=menu,
        )
        self.tray_icon.run()


if __name__ == "__main__":
    BridgeApp().run()

"""Async HTTP + WebSocket server managing pairing lifecycle and real-time Windows typing injection."""

from __future__ import annotations

import asyncio
import io
import json
import secrets
import socket
import time
from pathlib import Path
from typing import Callable, Optional

from aiohttp import WSMsgType, web
from PIL import Image, ImageDraw
import qrcode

from focus_monitor import FocusMonitor, FocusState
from net_utils import QuickTunnelManager, list_local_interfaces, pick_best_ip, send_bark_push
from win_input import (
    check_firewall_rule_exists,
    confirm_popup,
    is_autostart_enabled,
    open_firewall_port_elevated,
    send_backspace,
    send_enter,
    send_unicode_text,
    set_autostart,
)


class BridgeConfig:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.bark_url: str = ""
        self.port: int = 18765
        self.preferred_ip: str = ""
        self.auto_push_on_start: bool = True
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.bark_url = str(data.get("bark_url", "")).strip()
            self.port = int(data.get("port", 18765))
            self.preferred_ip = str(data.get("preferred_ip", "")).strip()
            self.auto_push_on_start = bool(data.get("auto_push_on_start", True))
        except Exception:
            pass

    def save(self) -> None:
        data = {
            "bark_url": self.bark_url,
            "port": self.port,
            "preferred_ip": self.preferred_ip,
            "auto_push_on_start": self.auto_push_on_start,
        }
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_app_icon_png(size: int = 180) -> bytes:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Rounded deep indigo background
    draw.rounded_rectangle([0, 0, size - 1, size - 1], radius=size // 4, fill=(36, 41, 74, 255))
    # Starlight violet-cyan accent keyboard keys (3x3 T9 grid!)
    pad = int(size * 0.20)
    gap = int(size * 0.06)
    cell = (size - pad * 2 - gap * 2) // 3
    colors = [
        (124, 152, 255, 255),
        (164, 138, 255, 255),
        (235, 134, 214, 255),
    ]
    for r in range(3):
        for c in range(3):
            x0 = pad + c * (cell + gap)
            y0 = pad + r * (cell + gap)
            draw.rounded_rectangle(
                [x0, y0, x0 + cell, y0 + cell],
                radius=max(4, cell // 4),
                fill=colors[(r + c) % 3],
            )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class BridgeServer:
    """Manages pairing state, WebSockets, Bark push requests, and optional tunnel."""

    def __init__(
        self,
        project_dir: Path,
        config: BridgeConfig,
        on_state_change: Optional[Callable[[], None]] = None,
    ) -> None:
        self.project_dir = project_dir
        self.web_dir = project_dir / "web"
        self.config = config
        self.on_state_change = on_state_change

        self.pc_name = socket.gethostname()
        self.state: str = "IDLE"  # IDLE | PENDING_PAIR | CONNECTED | REJECTED | DISCONNECTED
        self.pair_token: Optional[str] = None
        self.session_token: Optional[str] = None
        self.last_status_note: str = "等待配对"
        self.ws_clients: set[web.WebSocketResponse] = set()
        self._reconnect_lock = asyncio.Lock()

        self.tunnel = QuickTunnelManager(project_dir)
        self.focus_monitor = FocusMonitor(on_change=self._on_focus_change, poll_interval=0.12)
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._icon_bytes = (
            (self.web_dir / "icon.png").read_bytes()
            if (self.web_dir / "icon.png").exists()
            else _build_app_icon_png(180)
        )
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._cached_ifaces = list_local_interfaces()
        self._firewall_ok_cache: Optional[bool] = None

    @property
    def is_tunnel_active(self) -> bool:
        return bool(self.tunnel.public_url)

    def current_base_url(self) -> str:
        if self.tunnel.public_url:
            return self.tunnel.public_url.rstrip("/")
        ip = pick_best_ip(self.config.preferred_ip or None)
        return f"http://{ip}:{self.config.port}"

    def current_pair_url(self) -> str:
        base = self.current_base_url()
        if self.state == "CONNECTED" and self.session_token:
            return f"{base}/pad?session={self.session_token}"
        if not self.pair_token:
            self.pair_token = secrets.token_urlsafe(18)
        return f"{base}/pair?token={self.pair_token}"

    def _on_focus_change(self, st: FocusState) -> None:
        if not self._loop or not self.ws_clients:
            return
        payload = {
            "type": "input_focus",
            "active": st.active,
            "focus_key": st.focus_key,
            "window": st.window_title,
            "pc_text": st.pc_text,
        }
        asyncio.run_coroutine_threadsafe(self._broadcast_json(payload), self._loop)

    async def _broadcast_json(self, payload: dict) -> None:
        for ws in list(self.ws_clients):
            try:
                await ws.send_json(payload)
            except Exception:
                pass

    def _notify_ui(self) -> None:
        if self.on_state_change:
            try:
                self.on_state_change()
            except Exception:
                pass

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        app = web.Application()
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/pair", self.handle_index)
        app.router.add_get("/pad", self.handle_index)
        app.router.add_get("/panel", self.handle_panel)
        app.router.add_get("/manifest.json", self.handle_manifest)
        app.router.add_get("/icon.png", self.handle_icon)
        app.router.add_get("/api/status", self.handle_status)
        app.router.add_post("/api/pair/accept", self.handle_pair_accept)
        app.router.add_post("/api/pair/reject", self.handle_pair_reject)
        app.router.add_post("/api/reconnect/request", self.handle_reconnect_request)
        app.router.add_get("/ws", self.handle_ws)
        # Localhost-only admin endpoints for modern Windows Control Panel
        app.router.add_get("/api/admin/state", self.handle_admin_state)
        app.router.add_get("/api/admin/qr.png", self.handle_admin_qr)
        app.router.add_post("/api/admin/pair", self.handle_admin_pair)
        app.router.add_post("/api/admin/disconnect", self.handle_admin_disconnect)
        app.router.add_post("/api/admin/config", self.handle_admin_config)
        app.router.add_post("/api/admin/tunnel", self.handle_admin_tunnel)
        app.router.add_post("/api/admin/autostart", self.handle_admin_autostart)
        app.router.add_post("/api/admin/firewall", self.handle_admin_firewall)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host="0.0.0.0", port=self.config.port)
        await self._site.start()
        self.focus_monitor.start()

    async def stop(self) -> None:
        self.focus_monitor.stop()
        await self.disconnect_phone(note="电脑端已退出")
        self.tunnel.stop()
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    async def request_pairing(self, reason: str = "电脑请求连接互联键盘") -> tuple[bool, str]:
        """Issue a fresh pairing token (or summon connected phone) and push via Bark."""
        if self.state == "CONNECTED" and self.session_token:
            click_url = f"{self.current_base_url()}/pad?session={self.session_token}"
            title = "互联键盘 · 呼出输入"
            body = f"{self.pc_name} 正在召唤你打字，点此立刻进入"
        else:
            self.pair_token = secrets.token_urlsafe(18)
            self.state = "PENDING_PAIR"
            self.last_status_note = "已向手机发起配对请求，等待确认"
            click_url = f"{self.current_base_url()}/pair?token={self.pair_token}"
            title = "互联键盘 · 配对请求"
            body = f"{reason}（{self.pc_name}），点此选择接受或拒绝"
            self._notify_ui()

        if not self.config.bark_url.strip():
            return False, "未填写 Bark 地址（可直接扫描电脑二维码配对）"

        ok, msg = await send_bark_push(
            bark_url=self.config.bark_url,
            title=title,
            body=body,
            click_url=click_url,
            group="互联键盘",
        )
        self.last_status_note = msg if ok else f"等待扫码（{msg}）"
        self._notify_ui()
        return ok, msg

    async def disconnect_phone(self, note: str = "电脑已手动断开连接") -> None:
        """Immediately revoke session token and kick all connected phone WebSockets."""
        self.session_token = None
        self.pair_token = None
        self.state = "DISCONNECTED"
        self.last_status_note = note

        clients = list(self.ws_clients)
        self.ws_clients.clear()
        for ws in clients:
            try:
                await ws.send_json({"type": "disconnected", "reason": note})
                await ws.close(code=4001, message=note.encode("utf-8"))
            except Exception:
                pass
        self._notify_ui()

    async def toggle_tunnel(self, enable: bool) -> tuple[bool, str]:
        if not enable:
            self.tunnel.stop()
            self.last_status_note = "已切回局域网直连模式"
            self._notify_ui()
            return True, "已关闭跨网模式"
        self.last_status_note = "正在建立跨网隧道（首次需自动下载 cloudflared）..."
        self._notify_ui()
        ok, res = await self.tunnel.start(self.config.port, auto_download=True)
        if ok:
            self.last_status_note = f"跨网模式已开启（5G 可直连）"
        else:
            self.last_status_note = res
        self._notify_ui()
        return ok, res

    # ---------------- HTTP & WebSocket Handlers ----------------

    def _is_localhost(self, request: web.Request) -> bool:
        return request.remote in ("127.0.0.1", "::1")

    async def handle_panel(self, request: web.Request) -> web.Response:
        if not self._is_localhost(request):
            return web.Response(status=403, text="Forbidden: Local PC access only")
        panel_path = self.web_dir / "panel.html"
        return web.Response(
            text=panel_path.read_text(encoding="utf-8"),
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_admin_state(self, request: web.Request) -> web.Response:
        if not self._is_localhost(request):
            return web.json_response({"ok": False}, status=403)
        if request.query.get("refresh_ifaces") == "1":
            self._cached_ifaces = await asyncio.to_thread(list_local_interfaces)
            self._firewall_ok_cache = await asyncio.to_thread(check_firewall_rule_exists, self.config.port)
        elif self._firewall_ok_cache is None:
            self._firewall_ok_cache = await asyncio.to_thread(check_firewall_rule_exists, self.config.port)

        return web.json_response(
            {
                "pc_name": self.pc_name,
                "state": self.state,
                "note": self.last_status_note,
                "bark_url": self.config.bark_url,
                "auto_push_on_start": self.config.auto_push_on_start,
                "autostart": is_autostart_enabled(),
                "preferred_ip": pick_best_ip(self.config.preferred_ip or None),
                "interfaces": [{"name": i.name, "ip": i.ip} for i in self._cached_ifaces],
                "tunnel_active": self.is_tunnel_active,
                "firewall_ok": bool(self._firewall_ok_cache),
                "pair_url": self.current_pair_url(),
            }
        )

    async def handle_admin_qr(self, request: web.Request) -> web.Response:
        if not self._is_localhost(request):
            return web.Response(status=403)
        url = self.current_pair_url()
        qr = qrcode.QRCode(border=1, box_size=6)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#111827", back_color="#ffffff").convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return web.Response(
            body=buf.getvalue(),
            content_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_admin_pair(self, request: web.Request) -> web.Response:
        if not self._is_localhost(request):
            return web.json_response({"ok": False}, status=403)
        try:
            body = await request.json()
        except Exception:
            body = {}
        ok, msg = await self.request_pairing(reason=str(body.get("reason", "电脑主动发起配对")))
        return web.json_response({"ok": ok, "message": msg})

    async def handle_admin_disconnect(self, request: web.Request) -> web.Response:
        if not self._is_localhost(request):
            return web.json_response({"ok": False}, status=403)
        await self.disconnect_phone("电脑端已手动断开连接")
        return web.json_response({"ok": True})

    async def handle_admin_config(self, request: web.Request) -> web.Response:
        if not self._is_localhost(request):
            return web.json_response({"ok": False}, status=403)
        body = await request.json()
        if "bark_url" in body:
            self.config.bark_url = str(body["bark_url"]).strip()
        if "auto_push_on_start" in body:
            self.config.auto_push_on_start = bool(body["auto_push_on_start"])
        if "preferred_ip" in body:
            self.config.preferred_ip = str(body["preferred_ip"]).strip()
        self.config.save()
        self._notify_ui()
        return web.json_response({"ok": True})

    async def handle_admin_tunnel(self, request: web.Request) -> web.Response:
        if not self._is_localhost(request):
            return web.json_response({"ok": False}, status=403)
        enable = not self.is_tunnel_active
        ok, msg = await self.toggle_tunnel(enable)
        if ok and enable and self.config.bark_url:
            await self.request_pairing(reason="已开启跨网模式，5G可直接连接")
        return web.json_response({"ok": ok, "message": msg, "tunnel_active": self.is_tunnel_active})

    async def handle_admin_autostart(self, request: web.Request) -> web.Response:
        if not self._is_localhost(request):
            return web.json_response({"ok": False}, status=403)
        body = await request.json()
        actual = set_autostart(bool(body.get("enabled", False)), self.project_dir)
        self._notify_ui()
        return web.json_response({"ok": True, "enabled": actual})

    async def handle_admin_firewall(self, request: web.Request) -> web.Response:
        if not self._is_localhost(request):
            return web.json_response({"ok": False}, status=403)
        exists = await asyncio.to_thread(check_firewall_rule_exists, self.config.port)
        if exists:
            self._firewall_ok_cache = True
            return web.json_response({"ok": True, "message": f"端口 {self.config.port} 已放行，无需重复设置"})
        ok = open_firewall_port_elevated(self.config.port)
        self._firewall_ok_cache = None
        return web.json_response(
            {
                "ok": ok,
                "message": "请在弹出的管理员授权框点击“是”" if ok else "未能唤起管理员授权，请手动放行端口 18765",
            }
        )

    async def handle_index(self, request: web.Request) -> web.Response:
        html_path = self.web_dir / "index.html"
        return web.Response(
            text=html_path.read_text(encoding="utf-8"),
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_manifest(self, request: web.Request) -> web.Response:
        manifest_path = self.web_dir / "manifest.json"
        return web.Response(
            text=manifest_path.read_text(encoding="utf-8"),
            content_type="application/manifest+json",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_icon(self, request: web.Request) -> web.Response:
        icon_file = self.web_dir / "icon.png"
        data = icon_file.read_bytes() if icon_file.exists() else self._icon_bytes
        return web.Response(body=data, content_type="image/png", headers={"Cache-Control": "no-store"})

    async def handle_status(self, request: web.Request) -> web.Response:
        pair_token = request.query.get("token", "")
        session_token = request.query.get("session", "") or request.headers.get("X-Session-Token", "")
        pair_valid = bool(pair_token and self.pair_token and secrets.compare_digest(pair_token, self.pair_token))
        session_valid = bool(
            self.state == "CONNECTED"
            and session_token
            and self.session_token
            and secrets.compare_digest(session_token, self.session_token)
        )
        return web.json_response(
            {
                "pc_name": self.pc_name,
                "state": self.state,
                "pair_valid": pair_valid,
                "session_valid": session_valid,
                "note": self.last_status_note,
                "tunnel_active": self.is_tunnel_active,
            }
        )

    async def handle_pair_accept(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "reason": "无效请求"}, status=400)

        token = str(body.get("token", ""))
        if not (token and self.pair_token and secrets.compare_digest(token, self.pair_token)):
            return web.json_response(
                {"ok": False, "reason": "配对请求已过期或失效，请重新发起配对"},
                status=403,
            )

        self.pair_token = None
        self.session_token = secrets.token_urlsafe(24)
        self.state = "CONNECTED"
        self.last_status_note = "手机已接受配对，可随时输入（直到关机或手动断开）"
        self._notify_ui()
        return web.json_response({"ok": True, "session_token": self.session_token})

    async def handle_pair_reject(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        token = str(body.get("token", ""))
        if token and self.pair_token and secrets.compare_digest(token, self.pair_token):
            self.pair_token = None
            self.state = "REJECTED"
            self.last_status_note = "手机端拒绝了本次配对（可随时重新发起）"
            self._notify_ui()
        return web.json_response({"ok": True})

    async def handle_reconnect_request(self, request: web.Request) -> web.Response:
        """Allow the phone to initiate reconnection after a previous rejection or disconnect."""
        if self._reconnect_lock.locked():
            return web.json_response({"ok": False, "reason": "电脑端正在等待你的确认弹窗，请看电脑屏幕"}, status=429)

        async with self._reconnect_lock:
            self.last_status_note = "手机正在请求重新连接，请在电脑弹窗确认..."
            self._notify_ui()
            allowed = await asyncio.to_thread(
                confirm_popup,
                "互联键盘 · 重新连接请求",
                f"检测到手机请求连接到本机（{self.pc_name}）进行键盘输入。\n\n是否允许连接？（允许后将保持到关机或手动断开）",
            )
            if not allowed:
                self.state = "REJECTED"
                self.last_status_note = "电脑端拒绝了手机的重连请求"
                self._notify_ui()
                return web.json_response({"ok": False, "reason": "电脑端拒绝了本次连接请求"}, status=403)

            self.pair_token = None
            self.session_token = secrets.token_urlsafe(24)
            self.state = "CONNECTED"
            self.last_status_note = "已允许手机重新连接，可随时输入"
            self._notify_ui()
            return web.json_response({"ok": True, "session_token": self.session_token})

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        session = request.query.get("session", "")
        ws = web.WebSocketResponse(heartbeat=25.0)
        await ws.prepare(request)

        if not (
            self.state == "CONNECTED"
            and session
            and self.session_token
            and secrets.compare_digest(session, self.session_token)
        ):
            await ws.send_json({"type": "unauthorized", "reason": "未配对或连接已被电脑断开"})
            await ws.close(code=4001)
            return ws

        self.ws_clients.add(ws)
        self.focus_monitor.set_client_count(len(self.ws_clients))
        self.last_status_note = f"手机在线输入中（已连接 {len(self.ws_clients)} 个页面）"
        self._notify_ui()
        fst = self.focus_monitor.state
        await ws.send_json(
            {
                "type": "ready",
                "pc_name": self.pc_name,
                "input_active": fst.active,
                "focus_key": fst.focus_key,
                "window": fst.window_title,
                "pc_text": fst.pc_text,
            }
        )

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                if self.state != "CONNECTED" or not self.session_token:
                    await ws.send_json({"type": "disconnected", "reason": "电脑端已断开连接"})
                    break
                try:
                    data = json.loads(msg.data)
                except Exception:
                    continue

                action = data.get("type")
                if action == "ping":
                    await ws.send_json({"type": "pong", "ts": time.time()})
                    continue
                if action == "sync_request":
                    fst = self.focus_monitor.state
                    await ws.send_json(
                        {
                            "type": "input_focus",
                            "active": fst.active,
                            "focus_key": fst.focus_key,
                            "window": fst.window_title,
                            "pc_text": fst.pc_text,
                            "force_sync": True,
                        }
                    )
                    continue

                # Strict sync guard: refuse injection if PC currently has no active text input
                if action in ("text", "backspace", "enter", "send_line"):
                    if not self.focus_monitor.state.active:
                        await ws.send_json({"type": "input_rejected", "active": False})
                        continue
                    self.focus_monitor.mark_phone_injection()

                if action == "text":
                    text = str(data.get("text", ""))
                    shift_nl = bool(data.get("newline_as_shift_enter", True))
                    if text:
                        await asyncio.to_thread(send_unicode_text, text, shift_nl)
                elif action == "backspace":
                    count = int(data.get("count", 1))
                    if count > 0:
                        await asyncio.to_thread(send_backspace, count)
                elif action == "enter":
                    shift = bool(data.get("shift", False))
                    await asyncio.to_thread(send_enter, shift)
                elif action == "send_line":
                    text = str(data.get("text", ""))
                    press_enter = bool(data.get("press_enter", True))
                    shift_enter = bool(data.get("shift_enter", False))
                    if text:
                        await asyncio.to_thread(send_unicode_text, text, True)
                    if press_enter:
                        await asyncio.to_thread(send_enter, shift_enter)
        finally:
            self.ws_clients.discard(ws)
            self.focus_monitor.set_client_count(len(self.ws_clients))
            if self.state == "CONNECTED":
                self.last_status_note = (
                    f"手机在线输入中（已连接 {len(self.ws_clients)} 个页面）"
                    if self.ws_clients
                    else "已配对（手机息屏待命中，随时打开即可继续输入）"
                )
                self._notify_ui()

        return ws

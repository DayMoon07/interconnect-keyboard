"""Networking helpers: local IP discovery, Bark push notifications, and optional Cloudflare tunnel."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import socket
import subprocess
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import aiohttp


@dataclass
class NetworkInterface:
    name: str
    ip: str
    priority: int  # lower is better


def _score_interface(name: str, ip: str) -> int:
    lower = name.lower()
    # Deprioritize virtual / VPN / CGNAT adapters
    if ip.startswith("100.") or ip.startswith("169.254."):
        return 80
    if any(k in lower for k in ("vethernet", "vmware", "virtual", "docker", "wsl", "tailscale", "clash", "mihomo", "tun", "tap", "vpn", "zerotier", "loopback")):
        return 75
    # Prioritize Windows Mobile Hotspot & Wi-Fi & Ethernet
    if ip.startswith("192.168.137.") or "local area connection*" in lower or "本地连接*" in lower:
        return 10  # Windows Mobile Hotspot (great when outside with no router!)
    if any(k in lower for k in ("wlan", "wi-fi", "wifi", "无线")):
        return 15
    if any(k in lower for k in ("ethernet", "以太网")):
        return 20
    if ip.startswith("172.20.10."):
        return 12  # iPhone Personal Hotspot (Wi-Fi or USB!)
    return 40


def list_local_interfaces() -> list[NetworkInterface]:
    """Return active non-loopback IPv4 interfaces sorted by usefulness."""
    interfaces: list[NetworkInterface] = []
    try:
        ps = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Get-NetIPAddress -AddressFamily IPv4 | "
            "Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | "
            "Select-Object InterfaceAlias, IPAddress | ConvertTo-Json -Compress"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        raw = proc.stdout.strip()
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [data]
            seen: set[str] = set()
            for item in data:
                ip = str(item.get("IPAddress", "")).strip()
                name = str(item.get("InterfaceAlias", "未知网卡")).strip()
                if ip and ip not in seen:
                    seen.add(ip)
                    interfaces.append(NetworkInterface(name=name, ip=ip, priority=_score_interface(name, ip)))
    except Exception:
        pass

    if not interfaces:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            interfaces.append(NetworkInterface(name="默认网卡", ip=ip, priority=20))
        except Exception:
            interfaces.append(NetworkInterface(name="本机", ip="127.0.0.1", priority=99))

    interfaces.sort(key=lambda x: (x.priority, x.ip))
    return interfaces


def pick_best_ip(preferred_ip: Optional[str] = None) -> str:
    ifaces = list_local_interfaces()
    if preferred_ip and any(i.ip == preferred_ip for i in ifaces):
        return preferred_ip
    return ifaces[0].ip if ifaces else "127.0.0.1"


def normalize_bark_base(raw_url: str) -> str:
    """Normalize whatever the user copied from Bark App into `https://host/device_key`."""
    raw = raw_url.strip()
    if not raw:
        return ""
    if not raw.startswith("http://") and not raw.startswith("https://"):
        # User pasted just the Bark device key
        return f"https://api.day.app/{raw.strip('/')}"
    parsed = urllib.parse.urlsplit(raw)
    segments = [seg for seg in parsed.path.split("/") if seg]
    if not segments:
        return ""
    # Bark app sample URL looks like https://api.day.app/<key>/这里改成你自己的推送内容
    device_key = segments[0]
    return f"{parsed.scheme}://{parsed.netloc}/{device_key}"


async def send_bark_push(
    bark_url: str,
    title: str,
    body: str,
    click_url: str,
    group: str = "PhoneIMEBridge",
    level: str = "timeSensitive",
) -> tuple[bool, str]:
    """Send an iOS push notification via Bark with a direct click-to-open URL."""
    base = normalize_bark_base(bark_url)
    if not base:
        return False, "未配置 Bark 推送地址"

    payload = {
        "title": title,
        "body": body,
        "url": click_url,
        "group": group,
        "level": level,
        "isArchive": 0,
    }
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(base, json=payload) as resp:
                text = await resp.text()
                if resp.status == 200:
                    return True, "推送已发送至 iPhone"
                return False, f"Bark 返回状态 {resp.status}: {text[:120]}"
    except Exception as exc:
        return False, f"推送失败: {exc}"


class QuickTunnelManager:
    """Optional Cloudflare Quick Tunnel (trycloudflare.com) for PC Wi-Fi + iPhone 5G."""

    DOWNLOAD_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    URL_PATTERN = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")

    def __init__(self, project_dir: Path) -> None:
        self.project_dir = project_dir
        self.proc: Optional[subprocess.Popen] = None
        self.public_url: Optional[str] = None

    def find_binary(self) -> Optional[Path]:
        local_bin = self.project_dir / "cloudflared.exe"
        if local_bin.exists():
            return local_bin
        found = shutil.which("cloudflared")
        if found:
            return Path(found)
        return None

    def download_binary(self) -> Path:
        target = self.project_dir / "cloudflared.exe"
        tmp = self.project_dir / "cloudflared.exe.part"
        urllib.request.urlretrieve(self.DOWNLOAD_URL, tmp)
        tmp.replace(target)
        return target

    async def start(self, port: int, auto_download: bool = True) -> tuple[bool, str]:
        self.stop()
        binary = self.find_binary()
        if not binary:
            if not auto_download:
                return False, "未找到 cloudflared.exe"
            try:
                binary = await asyncio.to_thread(self.download_binary)
            except Exception as exc:
                return False, f"下载 cloudflared 失败: {exc}"

        try:
            self.proc = subprocess.Popen(
                [str(binary), "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as exc:
            return False, f"启动隧道失败: {exc}"

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 20.0
        while loop.time() < deadline:
            if self.proc.poll() is not None:
                return False, "cloudflared 意外退出"
            line = await asyncio.to_thread(self.proc.stdout.readline)
            if not line:
                await asyncio.sleep(0.1)
                continue
            m = self.URL_PATTERN.search(line)
            if m:
                self.public_url = m.group(0)
                return True, self.public_url

        self.stop()
        return False, "等待跨网隧道地址超时"

    def stop(self) -> None:
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
        self.public_url = None

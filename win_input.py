"""Windows native Unicode text & keystroke injection + startup & dialog helpers.

Uses Win32 SendInput with KEYEVENTF_UNICODE so Chinese / emoji text is injected
directly into the focused cursor without touching or overwriting the clipboard.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import subprocess
import sys
import time
from pathlib import Path

user32 = ctypes.WinDLL("user32", use_last_error=True)

# Constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

VK_BACK = 0x08
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312

MB_YESNO = 0x00000004
MB_ICONQUESTION = 0x00000020
MB_TOPMOST = 0x00040000
MB_SETFOREGROUND = 0x00010000
IDYES = 6

ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_union",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_union", _INPUT_UNION),
    ]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT


def _send_inputs(inputs: list[INPUT]) -> int:
    if not inputs:
        return 0
    arr = (INPUT * len(inputs))(*inputs)
    return int(user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))


def _make_vk_input(vk: int, keyup: bool = False) -> INPUT:
    flags = KEYEVENTF_KEYUP if keyup else 0
    return INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0),
    )


def _make_unicode_pair(code_unit: int) -> tuple[INPUT, INPUT]:
    down = INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0),
    )
    up = INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(
            wVk=0,
            wScan=code_unit,
            dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
            time=0,
            dwExtraInfo=0,
        ),
    )
    return down, up


def send_enter(shift: bool = False) -> None:
    """Press Enter (or Shift+Enter for newline in chat apps)."""
    events: list[INPUT] = []
    if shift:
        events.append(_make_vk_input(VK_SHIFT, keyup=False))
    events.append(_make_vk_input(VK_RETURN, keyup=False))
    events.append(_make_vk_input(VK_RETURN, keyup=True))
    if shift:
        events.append(_make_vk_input(VK_SHIFT, keyup=True))
    _send_inputs(events)


def send_backspace(count: int = 1) -> None:
    """Press Backspace `count` times."""
    count = max(0, min(int(count), 200))
    if count == 0:
        return
    events: list[INPUT] = []
    for _ in range(count):
        events.append(_make_vk_input(VK_BACK, keyup=False))
        events.append(_make_vk_input(VK_BACK, keyup=True))
    _send_inputs(events)


def send_unicode_text(text: str, newline_as_shift_enter: bool = True) -> None:
    """Inject arbitrary Unicode text (Chinese, ASCII, emojis) directly into focused window.

    Uses UTF-16LE code units so surrogate pairs (emojis) also work reliably.
    """
    if not text:
        return

    # Normalize CRLF -> LF
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    parts = normalized.split("\n")

    for idx, segment in enumerate(parts):
        if segment:
            utf16 = segment.encode("utf-16-le")
            events: list[INPUT] = []
            for i in range(0, len(utf16), 2):
                code_unit = int.from_bytes(utf16[i : i + 2], "little")
                down, up = _make_unicode_pair(code_unit)
                events.append(down)
                events.append(up)
            # Chunk sends to avoid overflowing Windows input queue on long pastes
            chunk_size = 60  # 30 UTF-16 code units per batch
            for start in range(0, len(events), chunk_size):
                _send_inputs(events[start : start + chunk_size])
                if start + chunk_size < len(events):
                    time.sleep(0.004)
        if idx < len(parts) - 1:
            send_enter(shift=newline_as_shift_enter)
            time.sleep(0.006)


def confirm_popup(title: str, message: str) -> bool:
    """Show a topmost native Windows Yes/No confirmation box."""
    flags = MB_YESNO | MB_ICONQUESTION | MB_TOPMOST | MB_SETFOREGROUND
    res = user32.MessageBoxW(0, message, title, flags)
    return res == IDYES


def startup_vbs_path() -> Path:
    appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "PhoneIMEBridge.vbs"


def is_autostart_enabled() -> bool:
    return startup_vbs_path().exists()


def set_autostart(enabled: bool, project_dir: Path) -> bool:
    """Create or remove a silent VBScript launcher in Windows Startup folder."""
    vbs = startup_vbs_path()
    if not enabled:
        if vbs.exists():
            vbs.unlink()
        return False

    pythonw = project_dir / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw.exists():
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if not pythonw.exists():
            pythonw = Path(sys.executable)

    app_py = project_dir / "app.py"
    script = (
        'Set WshShell = CreateObject("WScript.Shell")\n'
        f'WshShell.CurrentDirectory = "{project_dir}"\n'
        f'WshShell.Run """{pythonw}"" ""{app_py}""", 0, False\n'
    )
    vbs.parent.mkdir(parents=True, exist_ok=True)
    vbs.write_text(script, encoding="utf-8")
    return True


def open_firewall_port_elevated(port: int) -> bool:
    """Prompt UAC once to add a Windows Firewall inbound rule for the local port."""
    rule_name = f"PhoneIMEBridge-TCP-{port}"
    ps_cmd = (
        f"if (-not (Get-NetFirewallRule -DisplayName '{rule_name}' -ErrorAction SilentlyContinue)) {{ "
        f"New-NetFirewallRule -DisplayName '{rule_name}' -Direction Inbound -Protocol TCP "
        f"-LocalPort {port} -Action Allow -Profile Any | Out-Null }}"
    )
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(
            None,
            "runas",
            "powershell.exe",
            f'-NoProfile -WindowStyle Hidden -Command "{ps_cmd}"',
            None,
            0,
        )
        return int(ret) > 32
    except Exception:
        return False


def check_firewall_rule_exists(port: int) -> bool:
    rule_name = f"PhoneIMEBridge-TCP-{port}"
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                f"if (Get-NetFirewallRule -DisplayName '{rule_name}' -ErrorAction SilentlyContinue) {{ 'YES' }} else {{ 'NO' }}",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return "YES" in proc.stdout
    except Exception:
        return False

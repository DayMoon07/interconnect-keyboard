"""Lightweight Windows active text-input detector (Win32 Caret + UI Automation).

Detects in ~1ms whether the current Windows foreground focus is an editable
text input (with an active blinking caret / editable Edit / Document control),
and tracks a focus identity key so the phone knows whether focus returned to
the same input or moved to a different window/control.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

user32 = ctypes.WinDLL("user32", use_last_error=True)

UIA_COMBOBOX = 50003
UIA_EDIT = 50004
UIA_DOCUMENT = 50030

# Desktop / shell classes that are never text inputs
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


@dataclass(frozen=True)
class FocusState:
    active: bool
    focus_key: str
    window_title: str
    pc_text: str = ""


def _get_window_text(hwnd: int) -> str:
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buf, 256)
    return buf.value.strip()


def _get_class_name(hwnd: int) -> str:
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value.strip()


class FocusMonitor:
    """Polls Windows focused element on a dedicated COM STA thread when clients are connected."""

    def __init__(
        self,
        on_change: Optional[Callable[[FocusState], None]] = None,
        poll_interval: float = 0.12,
    ) -> None:
        self.on_change = on_change
        self.poll_interval = poll_interval
        self.state = FocusState(active=False, focus_key="", window_title="", pc_text="")
        self._active_clients = 0
        self._last_injection_ts = 0.0
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def mark_phone_injection(self) -> None:
        self._last_injection_ts = time.monotonic()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, name="FocusMonitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake_evt.set()

    def set_client_count(self, count: int) -> None:
        with self._lock:
            self._active_clients = max(0, int(count))
        if count > 0:
            self._wake_evt.set()

    def _run(self) -> None:
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        uia = None
        cr = None
        ids = {}
        try:
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen.UIAutomationClient import (
                CUIAutomation,
                IUIAutomation,
                IUIAutomationTextPattern,
                IUIAutomationTextPattern2,
                IUIAutomationValuePattern,
                UIA_AriaRolePropertyId,
                UIA_ControlTypePropertyId,
                UIA_IsEnabledPropertyId,
                UIA_IsPasswordPropertyId,
                UIA_IsTextEditPatternAvailablePropertyId,
                UIA_IsTextPattern2AvailablePropertyId,
                UIA_IsTextPatternAvailablePropertyId,
                UIA_IsValuePatternAvailablePropertyId,
                UIA_NamePropertyId,
                UIA_RuntimeIdPropertyId,
                UIA_TextPattern2Id,
                UIA_TextPatternId,
                UIA_ValueIsReadOnlyPropertyId,
                UIA_ValuePatternId,
            )

            uia = comtypes.client.CreateObject(CUIAutomation, interface=IUIAutomation)
            cr = uia.CreateCacheRequest()
            for pid in (
                UIA_ControlTypePropertyId,
                UIA_AriaRolePropertyId,
                UIA_NamePropertyId,
                UIA_IsEnabledPropertyId,
                UIA_IsPasswordPropertyId,
                UIA_IsValuePatternAvailablePropertyId,
                UIA_ValueIsReadOnlyPropertyId,
                UIA_IsTextPatternAvailablePropertyId,
                UIA_IsTextPattern2AvailablePropertyId,
                UIA_IsTextEditPatternAvailablePropertyId,
                UIA_RuntimeIdPropertyId,
            ):
                cr.AddProperty(pid)

            ids = {
                "aria": UIA_AriaRolePropertyId,
                "name": UIA_NamePropertyId,
                "is_pw": UIA_IsPasswordPropertyId,
                "val_avail": UIA_IsValuePatternAvailablePropertyId,
                "val_ro": UIA_ValueIsReadOnlyPropertyId,
                "val_id": UIA_ValuePatternId,
                "val_iface": IUIAutomationValuePattern,
                "txt_avail": UIA_IsTextPatternAvailablePropertyId,
                "txt_id": UIA_TextPatternId,
                "txt_iface": IUIAutomationTextPattern,
                "txt2_avail": UIA_IsTextPattern2AvailablePropertyId,
                "txtedit_avail": UIA_IsTextEditPatternAvailablePropertyId,
                "txt2_id": UIA_TextPattern2Id,
                "runtime_id": UIA_RuntimeIdPropertyId,
                "tp2_iface": IUIAutomationTextPattern2,
            }
        except Exception:
            uia = None

        try:
            while not self._stop_evt.is_set():
                with self._lock:
                    has_clients = self._active_clients > 0

                if not has_clients:
                    self._wake_evt.wait(timeout=0.5)
                    self._wake_evt.clear()
                    continue

                new_state = self._probe_once(uia, cr, ids)
                focus_changed = (
                    new_state.active != self.state.active
                    or new_state.focus_key != self.state.focus_key
                )
                text_changed = new_state.active and (new_state.pc_text != self.state.pc_text)
                quiet_after_phone = (time.monotonic() - self._last_injection_ts) >= 0.75

                if focus_changed or (text_changed and quiet_after_phone):
                    self.state = new_state
                    if self.on_change:
                        try:
                            self.on_change(new_state)
                        except Exception:
                            pass
                elif new_state.active:
                    # Keep internal state fresh without interrupting active phone typing
                    self.state = new_state

                self._stop_evt.wait(self.poll_interval)
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass

    def _probe_once(self, uia, cr, ids: dict) -> FocusState:
        fg = user32.GetForegroundWindow()
        if not fg:
            return FocusState(active=False, focus_key="", window_title="")

        fg_cls = _get_class_name(fg)
        if fg_cls in _SHELL_CLASSES:
            return FocusState(active=False, focus_key="", window_title="")

        title = _get_window_text(fg)

        # 1. Fast Win32 Caret check (Notepad, Win32 Edit, classic Office, etc.)
        tid = user32.GetWindowThreadProcessId(fg, None)
        gti = GUITHREADINFO()
        gti.cbSize = ctypes.sizeof(GUITHREADINFO)
        if user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
            rc = gti.rcCaret
            has_win32_caret = bool(gti.hwndCaret) and (rc.right > rc.left or rc.bottom > rc.top)
            if has_win32_caret:
                focus_hwnd = gti.hwndFocus or gti.hwndCaret or fg
                if _get_class_name(focus_hwnd) not in _SHELL_CLASSES:
                    pc_text = self._read_uia_text_if_available(uia, cr, ids) or self._read_win32_text(focus_hwnd)
                    return FocusState(active=True, focus_key=f"w32:{fg}:{focus_hwnd}", window_title=title, pc_text=pc_text)

        # 2. Windows UI Automation check (Chrome, Edge, Antigravity, VS Code, WeChat, Terminal, etc.)
        if uia is None or cr is None:
            return FocusState(active=False, focus_key="", window_title=title)

        try:
            el = uia.GetFocusedElementBuildCache(cr)
            if not el:
                return FocusState(active=False, focus_key="", window_title=title)

            enabled = bool(el.CachedIsEnabled)
            if not enabled:
                return FocusState(active=False, focus_key="", window_title=title)

            ct = int(el.CachedControlType)
            aria = str(el.GetCachedPropertyValue(ids["aria"]) or "").strip().lower()
            val_avail = bool(el.GetCachedPropertyValue(ids["val_avail"]))
            val_ro = bool(el.GetCachedPropertyValue(ids["val_ro"])) if val_avail else False
            txt_avail = bool(el.GetCachedPropertyValue(ids["txt_avail"]))
            txt2_avail = bool(el.GetCachedPropertyValue(ids["txt2_avail"]))
            txtedit_avail = bool(el.GetCachedPropertyValue(ids["txtedit_avail"]))

            is_readonly = val_avail and val_ro
            is_editable = False

            if not is_readonly:
                if txtedit_avail:
                    # Official Windows UIA signal for live text editing & IME composition
                    # (covers modern chat boxes like Antigravity/Discord/Slack/WeChat/Chrome/Edge/Notepad)
                    is_editable = True
                elif ct == UIA_EDIT:
                    is_editable = True
                elif aria in ("textbox", "searchbox"):
                    is_editable = True
                elif ct == UIA_COMBOBOX and txt_avail:
                    # Editable comboboxes (search bars, @mention chat boxes) expose TextPattern,
                    # whereas read-only <select> dropdowns do not.
                    is_editable = True
                elif ct == UIA_DOCUMENT:
                    if val_avail and not val_ro:
                        is_editable = True
                    elif txt2_avail:
                        try:
                            pat = el.GetCurrentPattern(ids["txt2_id"])
                            if pat:
                                tp2 = pat.QueryInterface(ids["tp2_iface"])
                                is_act, _rng = tp2.GetCaretRange()
                                is_editable = bool(is_act)
                        except Exception:
                            is_editable = False
                elif txt2_avail:
                    try:
                        pat = el.GetCurrentPattern(ids["txt2_id"])
                        if pat:
                            tp2 = pat.QueryInterface(ids["tp2_iface"])
                            is_act, _rng = tp2.GetCaretRange()
                            is_editable = bool(is_act)
                    except Exception:
                        is_editable = False

            if not is_editable:
                return FocusState(active=False, focus_key="", window_title=title)

            try:
                rt_id = el.GetCachedPropertyValue(ids["runtime_id"])
                rt_key = ",".join(str(x) for x in rt_id) if rt_id else str(ct)
            except Exception:
                rt_key = str(ct)

            is_pw = bool(el.GetCachedPropertyValue(ids["is_pw"]))
            el_name = str(el.GetCachedPropertyValue(ids["name"]) or "").strip()
            pc_text = self._extract_el_text(el, ids, val_avail, txt_avail, el_name, is_pw)

            return FocusState(active=True, focus_key=f"uia:{fg}:{rt_key}", window_title=title, pc_text=pc_text)
        except Exception:
            return FocusState(active=False, focus_key="", window_title=title)

    @staticmethod
    def _clean_text(raw: Optional[str]) -> str:
        if not raw:
            return ""
        txt = raw.replace("\r\n", "\n").replace("\r", "\n")
        # Many rich-text editors append a single trailing sentinel newline
        if txt.endswith("\n") and len(txt) > 0:
            txt = txt[:-1]
        if len(txt) > 1500:
            return ""
        return txt

    def _extract_el_text(self, el, ids: dict, val_avail: bool, txt_avail: bool, el_name: str, is_pw: bool) -> str:
        if is_pw:
            return ""
        # Prefer ValuePattern first: accurate for <input>/<textarea>/contenteditable and avoids placeholder text
        if val_avail:
            try:
                pat = el.GetCurrentPattern(ids["val_id"])
                if pat:
                    val = pat.QueryInterface(ids["val_iface"]).CurrentValue
                    return self._clean_text(val)
            except Exception:
                pass
        # Fallback to TextPattern (e.g. Win11 Notepad, Word, RichEdit without ValuePattern)
        if txt_avail:
            try:
                pat = el.GetCurrentPattern(ids["txt_id"])
                if pat:
                    raw = pat.QueryInterface(ids["txt_iface"]).DocumentRange.GetText(1501)
                    cleaned = self._clean_text(raw)
                    # Guard against placeholder text masquerading as document text
                    if el_name and cleaned == el_name:
                        return ""
                    return cleaned
            except Exception:
                pass
        return ""

    def _read_uia_text_if_available(self, uia, cr, ids: dict) -> str:
        if uia is None or cr is None:
            return ""
        try:
            el = uia.GetFocusedElementBuildCache(cr)
            if not el:
                return ""
            is_pw = bool(el.GetCachedPropertyValue(ids["is_pw"]))
            val_avail = bool(el.GetCachedPropertyValue(ids["val_avail"]))
            txt_avail = bool(el.GetCachedPropertyValue(ids["txt_avail"]))
            el_name = str(el.GetCachedPropertyValue(ids["name"]) or "").strip()
            return self._extract_el_text(el, ids, val_avail, txt_avail, el_name, is_pw)
        except Exception:
            return ""

    def _read_win32_text(self, hwnd: int) -> str:
        if not hwnd:
            return ""
        try:
            WM_GETTEXTLENGTH = 0x000E
            WM_GETTEXT = 0x000D
            EM_GETPASSWORDCHAR = 0x00D2
            if user32.SendMessageW(hwnd, EM_GETPASSWORDCHAR, 0, 0) != 0:
                return ""
            length = int(user32.SendMessageW(hwnd, WM_GETTEXTLENGTH, 0, 0))
            if length <= 0 or length > 1500:
                return ""
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.SendMessageW(hwnd, WM_GETTEXT, length + 1, buf)
            return self._clean_text(buf.value)
        except Exception:
            return ""

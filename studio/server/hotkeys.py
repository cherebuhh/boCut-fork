"""Глобальные горячие клавиши Windows для live-нарезки.

Регистрируем хоткей через WinAPI RegisterHotKey в отдельном потоке с
собственным циклом сообщений. Работает, даже когда окно boCut свёрнуто
или в фокусе игра/OBS. Без сторонних зависимостей (только ctypes).
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
from ctypes import wintypes
from typing import Callable

log = logging.getLogger("studio.hotkeys")

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_SPECIAL_KEYS = {
    "space": 0x20,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "backspace": 0x08,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "left": 0x25,
    "right": 0x27,
    "up": 0x26,
    "down": 0x28,
    "minus": 0xBD,
    "plus": 0xBB,
    "comma": 0xBC,
    "period": 0xBE,
}

DEFAULT_HOTKEY = "ctrl+alt+b"


class HotkeyError(ValueError):
    """Не удалось разобрать или зарегистрировать сочетание клавиш."""


def parse_hotkey(spec: str) -> tuple[int, int]:
    """'ctrl+alt+m' -> (modifiers, virtual_key_code)."""
    raw = (spec or "").strip().lower()
    if not raw:
        raise HotkeyError("Пустое сочетание клавиш")
    parts = [p.strip() for p in raw.replace(" ", "+").split("+") if p.strip()]
    if not parts:
        raise HotkeyError(f"Некорректное сочетание: {spec}")

    mods = 0
    key_part = ""
    for part in parts:
        if part in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif part in ("alt", "option"):
            mods |= MOD_ALT
        elif part in ("shift",):
            mods |= MOD_SHIFT
        elif part in ("win", "windows", "super", "meta"):
            mods |= MOD_WIN
        else:
            if key_part:
                raise HotkeyError(f"В сочетании больше одной клавиши: {spec}")
            key_part = part

    if not key_part:
        raise HotkeyError(f"В сочетании нет клавиши: {spec}")

    if key_part in _SPECIAL_KEYS:
        vk = _SPECIAL_KEYS[key_part]
    elif len(key_part) == 1 and key_part.isalnum():
        vk = ord(key_part.upper())
    elif key_part.startswith("f") and key_part[1:].isdigit() and 1 <= int(key_part[1:]) <= 24:
        vk = 0x70 + int(key_part[1:]) - 1
    else:
        raise HotkeyError(f"Неизвестная клавиша '{key_part}' (пример: ctrl+alt+m или f8)")
    return mods | MOD_NOREPEAT, vk


class GlobalHotkey:
    """Регистрирует одно глобальное сочетание и вызывает callback при нажатии."""

    def __init__(self, spec: str, callback: Callable[[], None], hotkey_id: int = 0xB0C7) -> None:
        self.spec = (spec or DEFAULT_HOTKEY).strip() or DEFAULT_HOTKEY
        self.callback = callback
        self.hotkey_id = hotkey_id
        self.error: str = ""
        self.registered = False
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()

    def start(self) -> None:
        if not sys.platform.startswith("win"):
            self.error = "Глобальные хоткеи доступны только в Windows"
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run, name="bocut-hotkey", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def stop(self) -> None:
        tid = self._thread_id
        if tid and sys.platform.startswith("win"):
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostThreadMessageW.argtypes = [
                    wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
                ]
                user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        self.registered = False

    def _run(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.RegisterHotKey.argtypes = [
            wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT
        ]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT
        ]
        user32.GetMessageW.restype = ctypes.c_int
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        self._thread_id = int(kernel32.GetCurrentThreadId())
        try:
            mods, vk = parse_hotkey(self.spec)
        except HotkeyError as exc:
            self.error = str(exc)
            log.error("Хоткей '%s' не разобран: %s", self.spec, exc)
            self._ready.set()
            return

        ctypes.set_last_error(0)
        if not user32.RegisterHotKey(None, self.hotkey_id, mods, vk):
            err = ctypes.get_last_error()
            reason = (
                "это сочетание уже занято другой программой"
                if err == 1409
                else f"ошибка WinAPI {err}"
            )
            self.error = f"Не удалось занять {self.spec}: {reason}"
            log.warning(self.error)
            self._ready.set()
            return

        self.registered = True
        self.error = ""
        log.info("Глобальный хоткей зарегистрирован: %s", self.spec)
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while True:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret == 0 or ret == -1:
                    break
                if msg.message == WM_HOTKEY and int(msg.wParam) == self.hotkey_id:
                    try:
                        self.callback()
                    except Exception:
                        log.exception("Ошибка обработчика хоткея")
        finally:
            try:
                user32.UnregisterHotKey(None, self.hotkey_id)
            except Exception:
                pass
            self.registered = False

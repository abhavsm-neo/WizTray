"""Global hotkeys on top of pynput's low-level keyboard hook.

pynput's GlobalHotKeys matches keys by character, which breaks on Windows when
Ctrl/Alt are held (the reported character changes). Instead we match raw
virtual-key codes inside pynput's win32_event_filter, which also lets us
swallow the keystroke so it doesn't reach the focused application.

Combos use pynput's string format, e.g. "<ctrl>+<alt>+l", "<ctrl>+<shift>+<f9>".
"""

import ctypes
import logging

from pynput import keyboard

log = logging.getLogger(__name__)

WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105

MODIFIER_VKS = {
    0x10: "shift", 0xA0: "shift", 0xA1: "shift",
    0x11: "ctrl", 0xA2: "ctrl", 0xA3: "ctrl",
    0x12: "alt", 0xA4: "alt", 0xA5: "alt",
    0x5B: "cmd", 0x5C: "cmd",
}
MODIFIER_NAMES = {"shift": "shift", "ctrl": "ctrl", "alt": "alt", "cmd": "cmd", "win": "cmd"}
MODIFIER_ORDER = ["ctrl", "alt", "shift", "cmd"]

# Readable names for vk codes we may produce when recording a shortcut.
VK_NAMES = {
    0x08: "backspace", 0x09: "tab", 0x0D: "enter", 0x13: "pause", 0x1B: "esc",
    0x20: "space", 0x21: "page_up", 0x22: "page_down", 0x23: "end", 0x24: "home",
    0x25: "left", 0x26: "up", 0x27: "right", 0x28: "down", 0x2C: "print_screen",
    0x2D: "insert", 0x2E: "delete",
    0xAD: "media_volume_mute", 0xAE: "media_volume_down", 0xAF: "media_volume_up",
    0xB0: "media_next", 0xB1: "media_previous", 0xB3: "media_play_pause",
    **{0x70 + i: f"f{i + 1}" for i in range(24)},
}
NAME_VKS = {name: vk for vk, name in VK_NAMES.items()}

_VkKeyScanW = ctypes.windll.user32.VkKeyScanW
_VkKeyScanW.argtypes = [ctypes.c_wchar]
_VkKeyScanW.restype = ctypes.c_short


def parse(combo):
    """'<ctrl>+<alt>+l' -> (frozenset({'ctrl','alt'}), 0x4C). Raises ValueError."""
    combo = combo.strip().lower()
    if not combo:
        raise ValueError("empty shortcut")
    parts = combo.split("+")
    # Allow "+" itself as the final key: "<ctrl>++"
    if combo.endswith("++"):
        parts = parts[:-2] + ["+"]
    mods, key = set(), None
    for part in parts:
        if not part:
            raise ValueError(f"invalid shortcut: {combo}")
        if part.startswith("<") and part.endswith(">") and len(part) > 2:
            name = part[1:-1]
            base = name[:-2] if name.endswith(("_l", "_r")) else name
            if base in MODIFIER_NAMES:
                mods.add(MODIFIER_NAMES[base])
                continue
            if name in NAME_VKS:
                vk = NAME_VKS[name]
            elif name.isdigit():
                vk = int(name)
            else:
                raise ValueError(f"unknown key: {part}")
        elif len(part) == 1:
            if part.isalnum() and part.isascii():
                vk = ord(part.upper())
            else:
                scan = _VkKeyScanW(part)
                if scan == -1:
                    raise ValueError(f"key not on this keyboard layout: {part}")
                vk = scan & 0xFF
        else:
            raise ValueError(f"unknown key: {part}")
        if key is not None:
            raise ValueError(f"only one non-modifier key allowed: {combo}")
        key = vk
    if key is None:
        raise ValueError(f"shortcut needs a non-modifier key: {combo}")
    if not mods and not (0x70 <= key <= 0x87 or key in (0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB3)):
        raise ValueError(f"shortcut needs Ctrl, Alt, Shift or Win: {combo}")
    return frozenset(mods), key


def format_combo(mods, vk):
    """Inverse of parse(), used when recording a shortcut."""
    parts = [f"<{m}>" for m in MODIFIER_ORDER if m in mods]
    if 0x41 <= vk <= 0x5A or 0x30 <= vk <= 0x39:
        parts.append(chr(vk).lower())
    elif vk in VK_NAMES:
        parts.append(f"<{VK_NAMES[vk]}>")
    else:
        # Punctuation keys: use the character for this keyboard layout if there is one.
        char = chr(ctypes.windll.user32.MapVirtualKeyW(vk, 2) & 0xFFFF)  # MAPVK_VK_TO_CHAR
        parts.append(char if char.isprintable() and char not in "+ <>" and char else f"<{vk}>")
    return "+".join(parts)


def display(combo):
    """'<ctrl>+<alt>+<up>' -> 'Ctrl+Alt+Up'."""
    if not combo:
        return "—"
    out = []
    for part in combo.split("+"):
        name = part.strip("<>") or "+"
        name = {"cmd": "Win", "page_up": "PgUp", "page_down": "PgDn", "esc": "Esc"}.get(name, name)
        out.append(name.replace("_", " ").title() if len(name) > 1 else name.upper())
    return "+".join(out)


class HotkeyManager:
    def __init__(self, actions, repeatable=()):
        """actions: name -> callable. Names in `repeatable` fire again on key auto-repeat."""
        self.actions = actions
        self.repeatable = set(repeatable)
        self.paused = False
        self._bindings = {}
        self._mods = set()
        self._swallowed = set()
        self._listener = None

    def apply(self, mapping):
        """Install name -> combo bindings. Returns a list of error strings."""
        bindings, errors = {}, []
        for name, combo in mapping.items():
            if not combo or name not in self.actions:
                continue
            try:
                parsed = parse(combo)
            except ValueError as e:
                errors.append(f"{name}: {e}")
                continue
            if parsed in bindings:
                errors.append(f"{name}: {display(combo)} is already used by {bindings[parsed]}")
                continue
            bindings[parsed] = name
        self._bindings = bindings
        if self._listener is None:
            self._listener = keyboard.Listener(win32_event_filter=self._filter)
            self._listener.daemon = True
            self._listener.start()
        log.info("Hotkeys: %s", {n: format_combo(*k) for k, n in bindings.items()})
        return errors

    def stop(self):
        if self._listener is not None:
            self._listener.stop()
            self._listener = None

    def _filter(self, msg, data):
        vk = data.vkCode
        down = msg in (WM_KEYDOWN, WM_SYSKEYDOWN)
        up = msg in (WM_KEYUP, WM_SYSKEYUP)
        mod = MODIFIER_VKS.get(vk)
        if mod:
            if down:
                self._mods.add(mod)
            elif up and not self._is_held(mod, except_vk=vk):
                self._mods.discard(mod)
            return True
        if up and vk in self._swallowed:
            self._swallowed.discard(vk)
            self._listener.suppress_event()
        if not down or self.paused:
            return True
        # Key-ups can be missed (e.g. Win+L releases Win on the secure desktop), so
        # drop modifiers that aren't physically held any more.
        self._mods = {m for m in self._mods if self._is_held(m)}
        name = self._bindings.get((frozenset(self._mods), vk))
        if name is None:
            return True
        repeat = vk in self._swallowed
        if not repeat or name in self.repeatable:
            try:
                self.actions[name]()
            except Exception:
                log.exception("Hotkey action %s failed", name)
        self._swallowed.add(vk)
        self._listener.suppress_event()

    @staticmethod
    def _is_held(mod, except_vk=None):
        vks = {"shift": (0xA0, 0xA1), "ctrl": (0xA2, 0xA3), "alt": (0xA4, 0xA5), "cmd": (0x5B, 0x5C)}[mod]
        return any(ctypes.windll.user32.GetAsyncKeyState(v) & 0x8000 for v in vks if v != except_vk)

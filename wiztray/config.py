"""Settings persisted as JSON in %APPDATA%\\WizTray\\config.json."""

import copy
import json
import logging
import os
import threading

from . import APP_ID

log = logging.getLogger(__name__)

DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_ID)
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
LOG_PATH = os.path.join(DATA_DIR, "wiztray.log")
CRASH_PATH = os.path.join(DATA_DIR, "crash.log")

# Hotkey strings use pynput's format: modifiers in angle brackets, joined by "+".
# An empty string disables that hotkey.
DEFAULTS = {
    "ip": "",  # empty until the bulb is found by broadcast on first run
    "mac": "",
    "brightness_step": 10,
    "hotkeys": {
        "toggle": "<ctrl>+<alt>+l",
        "brighter": "<ctrl>+<alt>+<up>",
        "dimmer": "<ctrl>+<alt>+<down>",
        "warm": "<ctrl>+<alt>+w",
        "cool": "<ctrl>+<alt>+c",
        "panel": "<ctrl>+<alt>+k",
    },
    # What to do when the session locks / the PC sleeps: "nothing", "dim" or "off".
    "on_lock": "nothing",
    "on_sleep": "off",
    "dim_level": 10,
    "restore_on_return": True,
    "warm_kelvin": 2700,
    "cool_kelvin": 6500,
    # Left-clicking the tray icon: "panel" opens the control panel, "toggle" switches the bulb.
    "left_click": "panel",
    # Desktop widget; x/y are saved when you drag it (None = top-right corner).
    # compact: collapsed to the glowing orb; scale and opacity in percent.
    "widget": {"enabled": True, "x": None, "y": None, "locked": False,
               "compact": False, "scale": 100, "opacity": 100},
}

HOTKEY_LABELS = {
    "toggle": "Toggle on/off",
    "brighter": "Brighter",
    "dimmer": "Dimmer",
    "warm": "Warm white",
    "cool": "Cool white",
    "panel": "Open control panel",
}


class Config:
    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self._lock = threading.Lock()
        self.data = copy.deepcopy(DEFAULTS)
        self.load()

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                saved = json.load(f)
        except FileNotFoundError:
            self.save()
            return
        except (OSError, ValueError) as e:
            log.warning("Could not read %s (%s); using defaults", self.path, e)
            return
        for key, value in saved.items():
            if isinstance(DEFAULTS.get(key), dict) and isinstance(value, dict):
                self.data[key].update(value)
            elif key in DEFAULTS:
                self.data[key] = value

    def save(self):
        with self._lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2)
            os.replace(tmp, self.path)

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value

    def update(self, values):
        self.data.update(values)
        self.save()

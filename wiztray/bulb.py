"""Thread-safe wrapper around pywizlight.

pywizlight is asyncio based, so the bulb gets its own event loop running in a
daemon thread. Every public method can be called from any thread (tray menu,
hotkey hook, Tk) and returns a concurrent.futures.Future.
"""

import asyncio
import ipaddress
import logging
import socket
import threading
import time

from pywizlight import wizlight
from pywizlight.discovery import find_wizlights
from pywizlight.exceptions import WizLightError

log = logging.getLogger(__name__)

CMD_TIMEOUT = 2.5          # seconds before a command counts as failed
DISCOVERY_WAIT = 2.5       # seconds to listen for replies per broadcast address
REDISCOVER_COOLDOWN = 30   # don't flood the network when the bulb is just unplugged
POLL_INTERVAL = 30         # keep in sync with changes made from the phone app

MIN_KELVIN = 2200
MAX_KELVIN = 6500
MIN_DIMMING = 10

SCENES = [
    (1, "Ocean"), (2, "Romance"), (3, "Sunset"), (4, "Party"), (5, "Fireplace"),
    (6, "Cozy"), (7, "Forest"), (8, "Pastel colors"), (9, "Wake up"), (10, "Bedtime"),
    (11, "Warm white"), (12, "Daylight"), (13, "Cool white"), (14, "Night light"),
    (15, "Focus"), (16, "Relax"), (17, "True colors"), (18, "TV time"),
    (19, "Plant growth"), (20, "Spring"), (21, "Summer"), (22, "Fall"), (23, "Deep dive"),
    (24, "Jungle"), (25, "Mojito"), (26, "Club"), (27, "Christmas"), (28, "Halloween"),
    (29, "Candlelight"), (30, "Golden white"), (31, "Pulse"), (32, "Steampunk"),
]
SCENE_NAMES = dict(SCENES)

WHITE_PRESETS = [("Warm", 2700), ("Soft", 3000), ("Neutral", 4000), ("Daylight", 5000), ("Cool", 6500)]

COLOR_PRESETS = [
    ("Red", (255, 0, 0)), ("Orange", (255, 110, 0)), ("Yellow", (255, 200, 0)),
    ("Green", (0, 255, 0)), ("Cyan", (0, 255, 255)), ("Blue", (0, 0, 255)),
    ("Purple", (140, 0, 255)), ("Pink", (255, 0, 140)),
]


class BulbUnreachable(Exception):
    pass


def _broadcast_addresses(bulb_ip):
    """Subnet broadcasts for the saved IP and this PC's own interfaces (assuming /24), then global."""
    candidates = [bulb_ip]
    try:
        candidates += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    result = []
    for ip in candidates:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.version == 4 and addr.is_private and not addr.is_loopback:
            bcast = str(ipaddress.ip_network(f"{ip}/24", strict=False).broadcast_address)
            if bcast not in result:
                result.append(bcast)
    result.append("255.255.255.255")
    return result


class Bulb:
    def __init__(self, ip, mac="", on_change=None, on_address=None):
        """on_change() fires after state/online changes; on_address(ip, mac) when the
        bulb's address is learned or changes. Both run on the bulb thread."""
        self.ip = ip
        self.mac = (mac or "").lower()
        self.state = {}
        self.online = None  # None = not contacted yet
        self._on_change = on_change or (lambda: None)
        self._on_address = on_address or (lambda ip, mac: None)
        self._light = None
        self._last_discovery = 0.0
        self._poll_task = None
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, name="bulb", daemon=True).start()

    # ----- public API (any thread) -----------------------------------------

    def run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def call(self, coro, timeout):
        """Blocking variant; used by power events that must finish before sleep."""
        return self.run(coro).result(timeout)

    @property
    def is_on(self):
        return bool(self.state.get("state"))

    def refresh(self):
        return self.run(self._refresh())

    def toggle(self):
        return self.run(self._toggle())

    def set_power(self, on):
        return self.run(self._set({"state": bool(on)}))

    def set_brightness(self, pct):
        return self.run(self._set({"state": True, "dimming": _clamp(pct, MIN_DIMMING, 100)}))

    def step_brightness(self, delta):
        return self.run(self._step_brightness(delta))

    def step_temp(self, delta):
        return self.run(self._step_temp(delta))

    def set_temp(self, kelvin):
        return self.run(self._set({"state": True, "temp": _clamp(kelvin, MIN_KELVIN, MAX_KELVIN)}))

    def set_rgb(self, r, g, b):
        return self.run(self._set({"state": True, "r": int(r), "g": int(g), "b": int(b)}))

    def set_scene(self, scene_id, speed=None):
        params = {"state": True, "sceneId": int(scene_id)}
        if speed is not None:
            params["speed"] = _clamp(speed, 10, 200)
        return self.run(self._set(params))

    def set_speed(self, speed):
        return self.run(self._set({"speed": _clamp(speed, 10, 200)}))

    def apply(self, params, timeout=CMD_TIMEOUT, rediscover=True):
        """Raw setPilot; used where the default timeout/discovery behaviour is too slow."""
        return self.run(self._set(dict(params), timeout=timeout, rediscover=rediscover))

    def snapshot(self):
        return dict(self.state)

    def apply_snapshot(self, snap, rediscover=True):
        return self.run(self._apply_snapshot(snap, rediscover))

    def discover(self):
        """Future resolving to a list of (ip, mac) for every bulb that answers."""
        return self.run(self._discover())

    def set_address(self, ip, mac=None):
        def change():
            self._use_address(ip, self.mac if mac is None else mac)
        self._loop.call_soon_threadsafe(change)

    def start_polling(self):
        def start():
            if self._poll_task is None:
                self._poll_task = self._loop.create_task(self._poll())
        self._loop.call_soon_threadsafe(start)

    def describe(self):
        if self.online is False:
            return "Bulb not reachable"
        if not self.state:
            return "Connecting…"
        if not self.is_on:
            return "Off"
        s = self.state
        parts = [f"{s.get('dimming', 100)}%"]
        if s.get("sceneId"):
            parts.append(SCENE_NAMES.get(s["sceneId"], f"Scene {s['sceneId']}"))
        elif s.get("temp"):
            parts.append(f"{s['temp']}K")
        elif "r" in s:
            parts.append("Color")
        return "On · " + " · ".join(parts)

    def color_hint(self):
        """Approximate RGB of the current light, for the tray icon."""
        s = self.state
        if not self.is_on:
            return None
        if s.get("temp") and not s.get("sceneId"):
            return kelvin_to_rgb(s["temp"])
        if "r" in s and not s.get("sceneId") and (s["r"] or s["g"] or s["b"]):
            return (s["r"], s["g"], s["b"])
        return (255, 214, 120)

    # ----- internals (bulb thread) -----------------------------------------

    async def _send(self, method, params=None, timeout=CMD_TIMEOUT, rediscover=True):
        msg = {"method": method, "params": params or {}}
        try:
            resp = await self._send_once(msg, timeout)
        except (WizLightError, asyncio.TimeoutError, OSError) as e:
            log.info("%s to %s failed: %r", method, self.ip, e)
            if not (rediscover and await self._rediscover()):
                self._set_online(False)
                raise BulbUnreachable(self._unreachable_text()) from e
            try:
                resp = await self._send_once(msg, timeout)
            except (WizLightError, asyncio.TimeoutError, OSError) as e2:
                self._set_online(False)
                raise BulbUnreachable(self._unreachable_text()) from e2
        first_contact = self.online is not True
        self._set_online(True)
        if first_contact and not self.mac:
            self._loop.create_task(self._learn_mac())
        return resp.get("result", {})

    def _unreachable_text(self):
        return f"No response from bulb at {self.ip}" if self.ip else "No WiZ bulb found on the network"

    async def _send_once(self, msg, timeout):
        if not self.ip:
            # First run: no address yet, so fall through to discovery.
            raise OSError("no bulb address yet")
        if self._light is None:
            self._light = wizlight(self.ip)
        return await asyncio.wait_for(self._light.send(msg), timeout)

    async def _learn_mac(self):
        try:
            cfg = await self._send("getSystemConfig", rediscover=False)
        except BulbUnreachable:
            return
        mac = (cfg.get("mac") or "").lower()
        if mac:
            self.mac = mac
            self._on_address(self.ip, self.mac)

    def _set_online(self, online):
        if self.online != online:
            self.online = online
            log.info("Bulb %s is %s", self.ip, "online" if online else "offline")
            self._on_change()

    async def _refresh(self, rediscover=True):
        result = await self._send("getPilot", rediscover=rediscover)
        if result != self.state:
            self.state = result
            self._on_change()
        return result

    async def _set(self, params, timeout=CMD_TIMEOUT, rediscover=True):
        # Update the cache first so rapid hotkey presses build on each other.
        self._merge(params)
        await self._send("setPilot", params, timeout=timeout, rediscover=rediscover)

    def _merge(self, params):
        s = dict(self.state)
        if "r" in params:
            for k in ("temp", "c", "w"):
                s.pop(k, None)
            s["sceneId"] = 0
        elif "temp" in params:
            for k in ("r", "g", "b", "c", "w"):
                s.pop(k, None)
            s["sceneId"] = 0
        elif "sceneId" in params:
            for k in ("r", "g", "b", "c", "w", "temp"):
                s.pop(k, None)
        s.update(params)
        self.state = s
        self._on_change()

    async def _toggle(self):
        if not self.state:
            await self._refresh()
        await self._set({"state": not self.is_on})

    async def _step_brightness(self, delta):
        if not self.state:
            await self._refresh()
        if not self.is_on:
            if delta > 0:
                await self._set({"state": True, "dimming": MIN_DIMMING})
            return
        current = int(self.state.get("dimming", 100))
        target = _clamp(current + delta, MIN_DIMMING, 100)
        if target != current:
            await self._set({"state": True, "dimming": target})

    async def _step_temp(self, delta):
        if not self.state:
            await self._refresh()
        s = self.state
        # From a color or scene there's no current white to step from, so start mid-range.
        base = s["temp"] if s.get("temp") and not s.get("sceneId") else 4000
        target = _clamp(base + delta, MIN_KELVIN, MAX_KELVIN)
        if target != s.get("temp") or not self.is_on:
            await self._set({"state": True, "temp": target})

    async def _apply_snapshot(self, snap, rediscover):
        if not snap.get("state"):
            await self._set({"state": False}, rediscover=rediscover)
            return
        params = {"state": True, "dimming": snap.get("dimming", 100)}
        if snap.get("sceneId"):
            params["sceneId"] = snap["sceneId"]
            if "speed" in snap:
                params["speed"] = snap["speed"]
        elif snap.get("temp"):
            params["temp"] = snap["temp"]
        elif "r" in snap:
            params.update({k: snap[k] for k in ("r", "g", "b", "c", "w") if k in snap})
        await self._set(params, rediscover=rediscover)

    async def _discover(self):
        for address in _broadcast_addresses(self.ip):
            try:
                found = await find_wizlights(wait_time=DISCOVERY_WAIT, broadcast_address=address)
            except OSError as e:
                log.warning("Discovery on %s failed: %r", address, e)
                continue
            if found:
                bulbs = [(b.ip_address, (b.mac_address or "").lower()) for b in found]
                log.info("Discovered on %s: %s", address, bulbs)
                return bulbs
        log.info("Discovery found no bulbs")
        return []

    async def _rediscover(self):
        """Look for the bulb by broadcast. Returns True if it was found (possibly at a new IP)."""
        if time.monotonic() - self._last_discovery < REDISCOVER_COOLDOWN:
            return False
        self._last_discovery = time.monotonic()
        bulbs = await self._discover()
        if self.mac:
            match = next((b for b in bulbs if b[1] == self.mac), None)
        else:
            # Without a known MAC, only adopt a bulb when there's no ambiguity.
            match = bulbs[0] if len(bulbs) == 1 else None
        if not match:
            return False
        if match[0] != self.ip or match[1] != self.mac:
            self._use_address(*match)
        return True

    def _use_address(self, ip, mac):
        log.info("Using bulb at %s (mac %s)", ip, mac or "unknown")
        if self._light is not None:
            self._light._async_close()
            self._light = None
        changed_ip = ip != self.ip
        self.ip, self.mac = ip, (mac or "").lower()
        if changed_ip:
            self.online = None
            self.state = {}
        self._on_address(self.ip, self.mac)
        self._on_change()

    async def _poll(self):
        misses = 0
        while True:
            await asyncio.sleep(POLL_INTERVAL)
            try:
                # Rediscovering on every poll would spam broadcasts while the bulb is
                # switched off at the wall; do it occasionally in case its IP changed.
                await self._refresh(rediscover=misses % 10 == 9)
                misses = 0
            except BulbUnreachable:
                misses += 1
            except Exception:
                log.exception("Unexpected error while polling")


def _clamp(value, lo, hi):
    return max(lo, min(hi, int(round(value))))


def kelvin_to_rgb(kelvin):
    """Rough black-body color, good enough for a UI swatch."""
    import math
    t = kelvin / 100.0
    r = 255 if t <= 66 else 329.698727446 * ((t - 60) ** -0.1332047592)
    g = 99.4708025861 * math.log(t) - 161.1195681661 if t <= 66 else 288.1221695283 * ((t - 60) ** -0.0755148492)
    b = 255 if t >= 66 else (0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307)
    return tuple(int(max(0, min(255, v))) for v in (r, g, b))

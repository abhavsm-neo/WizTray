"""Wires the bulb, tray icon, hotkeys, session watcher and Tk UI together."""

import faulthandler
import logging
import logging.handlers
import os
import sys
import threading
import time

import pystray
from pystray import Menu, MenuItem as Item

from . import APP_ID, APP_NAME, __version__, winsys
from .bulb import COLOR_PRESETS, SCENES, WHITE_PRESETS, Bulb, BulbUnreachable
from .config import CRASH_PATH, DATA_DIR, LOG_PATH, Config
from .hotkeys import HotkeyManager
from .icons import bulb_image
from .ui import UI

log = logging.getLogger(__name__)

BRIGHTNESS_PRESETS = [10, 25, 50, 75, 100]
SUSPEND_TIMEOUT = 1.5   # Windows gives suspend handlers ~2 s
ERROR_NOTIFY_GAP = 60   # don't spam toasts while the bulb is unplugged


class App:
    def __init__(self):
        self.config = Config()
        self.bulb = Bulb(self.config["ip"], self.config["mac"],
                         on_change=self._bulb_changed, on_address=self._address_changed)
        self.ui = UI(self)
        self.hotkeys = HotkeyManager({
            "toggle": lambda: self.act(self.bulb.toggle),
            "brighter": lambda: self.act(self.bulb.step_brightness, self.config["brightness_step"]),
            "dimmer": lambda: self.act(self.bulb.step_brightness, -self.config["brightness_step"]),
            "warm": lambda: self.act(self.bulb.set_temp, self.config["warm_kelvin"]),
            "cool": lambda: self.act(self.bulb.set_temp, self.config["cool_kelvin"]),
            "panel": lambda: self.ui.post(self.ui.toggle_panel),
        }, repeatable={"brighter", "dimmer"})
        self.icon = pystray.Icon(APP_ID, bulb_image(None), APP_NAME, menu=self._menu())
        self.watcher = winsys.SessionWatcher(self._session_event)
        self._icon_key = None
        self._menu_key = None
        self._last_error = 0.0
        self._snapshot = None
        self._locked = False

    def run(self):
        errors = self.hotkeys.apply(self.config["hotkeys"])
        threading.Thread(target=self.icon.run, name="tray", daemon=True).start()
        self.watcher.start()
        if errors:
            self._notify("Some shortcuts couldn't be set:\n" + "\n".join(errors))
        if self.config["widget"]["enabled"]:
            self.ui.post(self.ui.set_widget_visible, True)
        self.act(self.bulb.refresh)  # falls back to discovery if the saved IP doesn't answer
        self.bulb.start_polling()
        try:
            winsys.refresh_startup_path()
        except OSError:
            log.exception("Couldn't update startup entry")
        self.ui.run()
        log.info("Quitting")
        self.hotkeys.stop()
        self.watcher.stop()
        self.icon.stop()

    def quit(self):
        self.icon.visible = False
        self.ui.quit()

    # ----- bulb commands -----------------------------------------------------

    def act(self, fn, *args):
        """Run a bulb command and surface failures as a tray notification."""
        fut = fn(*args)
        fut.add_done_callback(self._report)
        return fut

    def _report(self, fut):
        exc = fut.exception()
        if exc is None:
            return
        if isinstance(exc, BulbUnreachable):
            self._notify(f"{exc}. Check that it's powered, or use Find bulb on network.", error=True)
        else:
            log.error("Bulb command failed", exc_info=exc)
            self._notify(f"Something went wrong: {exc}", error=True)

    def _notify(self, message, error=False):
        if error:
            if time.monotonic() - self._last_error < ERROR_NOTIFY_GAP:
                return
            self._last_error = time.monotonic()
        try:
            self.icon.notify(message, APP_NAME)
        except Exception:
            log.warning("Notification failed: %s", message)

    # ----- reacting to the bulb ------------------------------------------------

    def _bulb_changed(self):
        b = self.bulb
        icon_key = (b.color_hint(), b.online is False)
        if icon_key != self._icon_key:
            self._icon_key = icon_key
            self.icon.icon = bulb_image(*icon_key)
        self.icon.title = f"{APP_NAME} — {b.describe()}"[:127]
        s = b.state
        menu_key = (b.describe(), b.is_on, s.get("dimming"), s.get("temp"), s.get("sceneId"))
        if menu_key != self._menu_key:
            self._menu_key = menu_key
            self.icon.update_menu()
        self.ui.post(self.ui.state_changed)

    def _address_changed(self, ip, mac):
        old_ip = self.config["ip"]
        if ip == old_ip and mac == self.config["mac"]:
            return
        self.config.update({"ip": ip, "mac": mac})
        if ip != old_ip:
            self._notify(f"Bulb found at its new address {ip}.")

    # ----- tray menu -----------------------------------------------------------

    def _cb(self, fn, *args):
        return lambda: self.act(fn, *args)

    def _menu(self):
        b = self.bulb
        click_toggles = self.config["left_click"] == "toggle"

        def dimming_is(p):
            return lambda _: b.is_on and b.state.get("dimming") == p

        def temp_is(k):
            return lambda _: b.is_on and not b.state.get("sceneId") and b.state.get("temp") == k

        def scene_is(i):
            return lambda _: b.is_on and b.state.get("sceneId") == i

        scenes = [Item(name, self._cb(b.set_scene, i), checked=scene_is(i), radio=True) for i, name in SCENES]
        return Menu(
            Item(lambda _: b.describe(), None, enabled=False),
            Item(lambda _: "Turn off" if b.is_on else "Turn on", self._cb(b.toggle), default=click_toggles),
            Menu.SEPARATOR,
            Item("Brightness", Menu(*[
                Item(f"{p}%", self._cb(b.set_brightness, p), checked=dimming_is(p), radio=True)
                for p in BRIGHTNESS_PRESETS])),
            Item("White", Menu(*[
                Item(f"{name}  ({k}K)", self._cb(b.set_temp, k), checked=temp_is(k), radio=True)
                for name, k in WHITE_PRESETS])),
            Item("Colors", Menu(*[Item(name, self._cb(b.set_rgb, *rgb)) for name, rgb in COLOR_PRESETS])),
            Item("Scenes", Menu(*scenes[:16], Item("More", Menu(*scenes[16:])))),
            Item("Pick a color…", lambda: self.ui.post(self.ui.pick_color)),
            Item("Control panel…", lambda: self.ui.post(self.ui.show_panel), default=not click_toggles),
            Menu.SEPARATOR,
            Item("Find bulb on network", self._find_bulb),
            Item("Desktop widget", lambda: self.set_widget_enabled(not self.config["widget"]["enabled"]),
                 checked=lambda _: self.config["widget"]["enabled"]),
            Item("Settings…", lambda: self.ui.post(self.ui.show_settings)),
            Item("Launch at startup", self._toggle_startup, checked=lambda _: winsys.is_startup_enabled()),
            Menu.SEPARATOR,
            Item(f"Quit {APP_NAME}", self.quit),
        )

    def set_widget_enabled(self, enabled):
        self.config.update({"widget": dict(self.config["widget"], enabled=enabled)})
        self.ui.post(self.ui.set_widget_visible, enabled)
        self.icon.update_menu()

    def _toggle_startup(self):
        try:
            winsys.set_startup(not winsys.is_startup_enabled())
        except OSError as e:
            self._notify(f"Couldn't change the startup setting: {e}", error=True)

    def _find_bulb(self):
        def done(fut):
            try:
                bulbs = fut.result()
            except Exception as e:
                self._notify(f"Search failed: {e}")
                return
            mac = self.config["mac"]
            match = next((x for x in bulbs if x[1] == mac), None) or (bulbs[0] if len(bulbs) == 1 else None)
            if match:
                self.bulb.set_address(*match)
                self.act(self.bulb.refresh)
                self._notify(f"Using bulb at {match[0]}.")
            elif bulbs:
                self._notify(f"Found {len(bulbs)} bulbs. Choose one in Settings.")
                self.ui.post(self.ui.show_settings)
            else:
                self._notify("No bulbs answered. Is the bulb powered and on this Wi-Fi?")
        self.bulb.discover().add_done_callback(done)

    # ----- settings --------------------------------------------------------------

    def apply_settings(self, values):
        old = dict(self.config.data)
        self.config.update(values)
        if values["ip"] != old["ip"] or values["mac"] != old["mac"]:
            self.bulb.set_address(values["ip"], values["mac"])
            self.act(self.bulb.refresh)
        errors = self.hotkeys.apply(self.config["hotkeys"])
        if errors:
            self._notify("Some shortcuts couldn't be set:\n" + "\n".join(errors))
        if values["left_click"] != old["left_click"]:
            self.icon.menu = self._menu()

    # ----- lock / sleep ------------------------------------------------------------

    def _session_event(self, event):
        log.info("Session event: %s", event)
        if event == "activate":
            self.ui.post(self.ui.show_panel)
        elif event == "lock":
            self._locked = True
            self._away(self.config["on_lock"], blocking=False)
        elif event == "suspend":
            self._away(self.config["on_sleep"], blocking=True)
        elif event == "unlock":
            self._locked = False
            self._back()
        elif event == "resume" and not self._locked:
            self._back()

    def _away(self, action, blocking):
        if action == "nothing" or not self.bulb.is_on:
            return
        if self._snapshot is None:
            self._snapshot = self.bulb.snapshot()
        if action == "dim":
            level = min(self.config["dim_level"], self.bulb.state.get("dimming", 100))
            params = {"dimming": level}
        else:
            params = {"state": False}
        if blocking:
            # The network goes down as soon as we return, so send it now and wait briefly.
            try:
                self.bulb.apply(params, timeout=SUSPEND_TIMEOUT, rediscover=False).result(SUSPEND_TIMEOUT + 0.3)
            except Exception as e:
                log.warning("Couldn't change bulb before sleep: %r", e)
        else:
            self.act(self.bulb.apply, params)

    def _back(self):
        snap, self._snapshot = self._snapshot, None
        if snap is None or not self.config["restore_on_return"]:
            return

        def restore():
            # After resume, Wi-Fi can take a while to reconnect.
            for attempt in range(8):
                try:
                    self.bulb.apply_snapshot(snap, rediscover=attempt >= 3).result(10)
                    log.info("Restored bulb state")
                    return
                except Exception as e:
                    log.info("Restore attempt %d failed: %r", attempt + 1, e)
                    time.sleep(4)
            log.warning("Gave up restoring bulb state")
        threading.Thread(target=restore, name="restore", daemon=True).start()


_crash_file = None


def _setup_logging():
    global _crash_file
    os.makedirs(DATA_DIR, exist_ok=True)
    handlers = [logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=512_000, backupCount=1, encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    # force=True: if anything configured logging during import, basicConfig would otherwise
    # silently do nothing and the log file would stay empty.
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("pywizlight").setLevel(logging.WARNING)

    # Uncaught errors in any thread, and native crashes, would otherwise vanish in a windowed exe.
    sys.excepthook = lambda *exc: log.critical("Uncaught exception", exc_info=exc)
    threading.excepthook = lambda a: log.critical("Uncaught exception in thread %s", a.thread and a.thread.name,
                                                  exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    _crash_file = open(CRASH_PATH, "a", encoding="utf-8")
    faulthandler.enable(_crash_file)


def main():
    _setup_logging()
    background = winsys.BACKGROUND_ARG in sys.argv[1:]
    if not winsys.acquire_single_instance():
        # Startup triggers (unlock, wake) fire while we're running; only a manual launch
        # should do anything, and then it just opens the panel of the running copy.
        log.info("Already running%s", "" if background else "; showing its control panel")
        if not background and not winsys.activate_running_instance():
            winsys.message_box(f"{APP_NAME} is already running. Look for the bulb icon in the system tray.",
                               APP_NAME)
        return
    winsys.set_dpi_aware()
    log.info("%s %s starting (pid %s%s)", APP_NAME, __version__, os.getpid(), ", background" if background else "")
    try:
        App().run()
    except Exception:
        log.exception("Fatal error")
        winsys.message_box(f"{APP_NAME} crashed. Details are in\n{LOG_PATH}", APP_NAME, error=True)
        raise

"""Tk windows: control panel, settings, color picker.

Tk lives on the main thread. Other threads (tray menu, hotkeys, bulb) hand work
to it with UI.post().
"""

import ctypes
import ipaddress
import logging
import os
import queue
import tkinter as tk
from tkinter import colorchooser, messagebox, ttk

from PIL import ImageTk

from . import APP_NAME, hotkeys, winsys
from .bulb import COLOR_PRESETS, MAX_KELVIN, MIN_DIMMING, MIN_KELVIN, SCENES, WHITE_PRESETS
from .config import DATA_DIR, HOTKEY_LABELS
from .icons import DEFAULT_FILL, bulb_image

log = logging.getLogger(__name__)

AWAY_ACTIONS = [("nothing", "Do nothing"), ("dim", "Dim"), ("off", "Turn off")]
CLICK_ACTIONS = [("panel", "Open control panel"), ("toggle", "Toggle on/off")]


def _hex(rgb):
    return "#%02x%02x%02x" % tuple(rgb)


class Throttle:
    """Call fn with the latest value at most once per interval (ms), always ending on the last value."""

    def __init__(self, widget, fn, interval=120):
        self.widget, self.fn, self.interval = widget, fn, interval
        self.value, self.job = None, None

    def __call__(self, value):
        self.value = value
        if self.job is None:
            self.job = self.widget.after(self.interval, self._fire)

    def _fire(self):
        self.job = None
        self.fn(self.value)


class UI:
    def __init__(self, app):
        self.app = app
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_NAME)
        self._icon = ImageTk.PhotoImage(bulb_image(DEFAULT_FILL, size=64))
        self.root.iconphoto(True, self._icon)
        ttk.Style(self.root).configure(".", font=("Segoe UI", 10))
        self._queue = queue.Queue()
        self.panel = None
        self.settings = None
        self.widget = None
        self.root.after(50, self._drain)

    def post(self, fn, *args):
        self._queue.put((fn, args))

    def _drain(self):
        try:
            while True:
                fn, args = self._queue.get_nowait()
                try:
                    fn(*args)
                except Exception:
                    log.exception("UI task failed")
        except queue.Empty:
            pass
        self.root.after(50, self._drain)

    def run(self):
        self.root.mainloop()

    def quit(self):
        self.post(self.root.quit)

    # ----- entry points (call via post) ------------------------------------

    def show_panel(self):
        if self.panel is None:
            self.panel = ControlPanel(self)
        self.panel.show()

    def toggle_panel(self):
        if self.panel is not None and self.panel.winfo_viewable():
            self.panel.withdraw()
        else:
            self.show_panel()

    def show_settings(self):
        if self.settings is None or not self.settings.winfo_exists():
            self.settings = SettingsWindow(self)
        _bring_to_front(self.settings)

    def set_widget_visible(self, visible):
        if visible and self.widget is None:
            from .widget import DesktopWidget
            self.widget = DesktopWidget(self)
        elif not visible and self.widget is not None:
            self.widget.destroy()
            self.widget = None

    def state_changed(self):
        if self.panel is not None:
            self.panel.sync()
        if self.widget is not None:
            self.widget.sync()

    def pick_color(self):
        s = self.app.bulb.state
        initial = _hex((s["r"], s["g"], s["b"])) if "r" in s and not s.get("sceneId") else "#ffd678"
        if self.panel is not None and self.panel.winfo_viewable():
            parent, temp = self.panel, None
        else:
            # A tiny invisible topmost window so the dialog opens in front, near the tray.
            temp = parent = tk.Toplevel(self.root)
            parent.overrideredirect(True)
            parent.attributes("-alpha", 0.0)
            _, _, right, bottom = winsys.work_area()
            parent.geometry(f"1x1+{right - 460}+{bottom - 420}")
            parent.attributes("-topmost", True)
            parent.lift()
            parent.focus_force()
        try:
            rgb, _ = colorchooser.askcolor(color=initial, parent=parent, title="Pick a bulb color")
        finally:
            if temp is not None:
                temp.destroy()
        if rgb:
            self.app.act(self.app.bulb.set_rgb, *(int(c) for c in rgb))


def _bring_to_front(win):
    # Don't toggle "-topmost" here: on Windows it stops ttk widgets from repainting.
    win.deiconify()
    win.lift()
    win.focus_force()
    try:
        ctypes.windll.user32.SetForegroundWindow(int(win.wm_frame(), 16))
    except (ValueError, OSError):
        pass


class ControlPanel(tk.Toplevel):
    def __init__(self, ui):
        super().__init__(ui.root)
        self.ui = ui
        self.app = ui.app
        self.bulb = ui.app.bulb
        self.title(APP_NAME)
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.withdraw)
        self.bind("<Escape>", lambda e: self.withdraw())
        self._syncing = False
        self._dragging = set()

        act = self.app.act
        f = ttk.Frame(self, padding=(18, 14, 18, 16))
        f.pack(fill="both", expand=True)
        f.columnconfigure(0, weight=1)

        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        top.columnconfigure(1, weight=1)
        self.swatch = tk.Canvas(top, width=22, height=22, highlightthickness=0)
        self.swatch.grid(row=0, column=0, padx=(0, 10))
        self.status = ttk.Label(top, font=("Segoe UI Semibold", 12))
        self.status.grid(row=0, column=1, sticky="w")
        self.power = ttk.Button(top, width=9, command=lambda: act(self.bulb.toggle))
        self.power.grid(row=0, column=2)

        # Brightness
        self.bri_label = self._heading(f, 1, "Brightness")
        self.bri = ttk.Scale(f, from_=MIN_DIMMING, to=100, length=320,
                             command=self._slider(Throttle(self, lambda v: act(self.bulb.set_brightness, v))))
        self.bri.grid(row=2, column=0, sticky="ew")
        self._track_drag(self.bri)

        # White temperature
        self.temp_label = self._heading(f, 3, "White")
        self.temp = ttk.Scale(f, from_=MIN_KELVIN, to=MAX_KELVIN, length=320,
                              command=self._slider(Throttle(self, lambda v: act(self.bulb.set_temp, v))))
        self.temp.grid(row=4, column=0, sticky="ew")
        self._track_drag(self.temp)
        self._syncing = True
        self.temp.set(WHITE_PRESETS[0][1])  # until the bulb reports a white temperature
        self._syncing = False
        whites = ttk.Frame(f)
        whites.grid(row=5, column=0, sticky="ew", pady=(4, 0))
        for i, (name, k) in enumerate(WHITE_PRESETS):
            whites.columnconfigure(i, weight=1)
            ttk.Button(whites, text=name, command=lambda k=k: act(self.bulb.set_temp, k)).grid(
                row=0, column=i, sticky="ew", padx=(0 if i == 0 else 3, 0))

        # Colors
        self._heading(f, 6, "Color")
        colors = ttk.Frame(f)
        colors.grid(row=7, column=0, sticky="ew")
        for i, (name, rgb) in enumerate(COLOR_PRESETS):
            sw = tk.Label(colors, bg=_hex(rgb), width=3, height=1, relief="flat", cursor="hand2",
                          borderwidth=0)
            sw.grid(row=0, column=i, padx=(0, 6), ipady=4)
            sw.bind("<Button-1>", lambda e, rgb=rgb: act(self.bulb.set_rgb, *rgb))
        ttk.Button(colors, text="Custom…", command=self.ui.pick_color).grid(row=0, column=len(COLOR_PRESETS),
                                                                         sticky="e")
        colors.columnconfigure(len(COLOR_PRESETS), weight=1)

        # Scenes
        self.speed_label = self._heading(f, 8, "Scene")
        scenes = ttk.Frame(f)
        scenes.grid(row=9, column=0, sticky="ew")
        scenes.columnconfigure(1, weight=1)
        self.scene = ttk.Combobox(scenes, state="readonly", width=18, values=[n for _, n in SCENES])
        self.scene.grid(row=0, column=0, sticky="w")
        self.scene.bind("<<ComboboxSelected>>", self._scene_selected)
        ttk.Label(scenes, text="Speed").grid(row=0, column=1, sticky="e", padx=(12, 6))
        self.speed = ttk.Scale(scenes, from_=10, to=200, length=110,
                               command=self._slider(Throttle(self, lambda v: act(self.bulb.set_speed, v), 250)))
        self.speed.grid(row=0, column=2, sticky="e")
        self._track_drag(self.speed)

        bottom = ttk.Frame(f)
        bottom.grid(row=10, column=0, sticky="ew", pady=(16, 0))
        ttk.Button(bottom, text="Settings…", command=self.ui.show_settings).pack(side="left")
        self.hint = ttk.Label(bottom, text=self._hotkey_hint(), foreground="#777")
        self.hint.pack(side="right")

        self.sync()

    def _heading(self, parent, row, text):
        label = ttk.Label(parent, text=text, font=("Segoe UI Semibold", 10))
        label.grid(row=row, column=0, sticky="w", pady=(12, 2))
        return label

    def _slider(self, send):
        def on_change(value):
            if not self._syncing:
                send(float(value))
                self._update_labels()
        return on_change

    def _track_drag(self, scale):
        scale.bind("<ButtonPress-1>", lambda e: self._dragging.add(scale), add="+")
        scale.bind("<ButtonRelease-1>", lambda e: self._dragging.discard(scale), add="+")

    def _hotkey_hint(self):
        combo = self.app.config["hotkeys"].get("toggle")
        return f"Toggle: {hotkeys.display(combo)}" if combo else ""

    def _scene_selected(self, _event):
        scene_id = SCENES[self.scene.current()][0]
        self.app.act(self.bulb.set_scene, scene_id, self.speed.get())

    def _update_labels(self):
        self.bri_label.config(text=f"Brightness  {int(self.bri.get())}%")
        self.temp_label.config(text=f"White  {int(round(self.temp.get() / 50) * 50)}K")

    def show(self):
        if not self.winfo_viewable():
            self.update_idletasks()
            _, _, right, bottom = winsys.work_area()
            w, h = self.winfo_reqwidth(), self.winfo_reqheight()
            self.geometry(f"+{right - w - 24}+{bottom - h - 60}")
        _bring_to_front(self)
        self.app.act(self.bulb.refresh)

    def sync(self):
        s = self.bulb.state
        self.status.config(text=self.bulb.describe())
        self.power.config(text="Turn off" if self.bulb.is_on else "Turn on")
        color = self.bulb.color_hint()
        self.swatch.delete("all")
        self.swatch.create_oval(2, 2, 20, 20, fill=_hex(color) if color else "#999", outline="#555")
        self._syncing = True
        try:
            if self.bri not in self._dragging and "dimming" in s:
                self.bri.set(s["dimming"])
            if self.temp not in self._dragging and s.get("temp"):
                self.temp.set(s["temp"])
            if self.speed not in self._dragging and "speed" in s:
                self.speed.set(s["speed"])
            ids = [i for i, _ in SCENES]
            if s.get("sceneId") in ids:
                self.scene.current(ids.index(s["sceneId"]))
            else:
                self.scene.set("")
        finally:
            self._syncing = False
        self._update_labels()


class SettingsWindow(tk.Toplevel):
    def __init__(self, ui):
        super().__init__(ui.root)
        self.ui = ui
        self.app = ui.app
        cfg = self.app.config
        self.title(f"{APP_NAME} settings")
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda e: self.close() if self.focus_get() not in self.entries.values() else None)
        # Global hotkeys would swallow the keys we're trying to record.
        self.app.hotkeys.paused = True

        f = ttk.Frame(self, padding=16)
        f.pack(fill="both", expand=True)

        # --- Bulb
        box = ttk.LabelFrame(f, text="Bulb", padding=10)
        box.grid(row=0, column=0, sticky="ew")
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="IP address").grid(row=0, column=0, sticky="w")
        self.ip = tk.StringVar(value=cfg["ip"])
        self.mac = cfg["mac"]
        self.found = {}
        self.ip_box = ttk.Combobox(box, textvariable=self.ip, width=18)
        self.ip_box.grid(row=0, column=1, sticky="w", padx=8)
        self.ip_box.bind("<<ComboboxSelected>>", lambda e: self._ip_picked())
        self.find_btn = ttk.Button(box, text="Find bulbs", command=self._find)
        self.find_btn.grid(row=0, column=2)
        self.bulb_status = ttk.Label(box, foreground="#666", text=self._mac_text())
        self.bulb_status.grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))

        # --- Hotkeys
        box = ttk.LabelFrame(f, text="Keyboard shortcuts", padding=10)
        box.grid(row=1, column=0, sticky="ew", pady=(12, 0))
        ttk.Label(box, text="Click a box and press the new shortcut. Backspace clears it.",
                  foreground="#666").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))
        self.combos = dict(cfg["hotkeys"])
        self.entries = {}
        for row, (name, label) in enumerate(HOTKEY_LABELS.items(), start=1):
            ttk.Label(box, text=label).grid(row=row, column=0, sticky="w", pady=2)
            entry = ttk.Entry(box, width=24, justify="center")
            entry.grid(row=row, column=1, padx=8, pady=2)
            entry.bind("<KeyPress>", lambda e, n=name: self._record(e, n))
            entry.bind("<KeyRelease>", lambda e, n=name: self._release(e, n))
            entry.bind("<FocusIn>", lambda e, n=name: self._begin_record(n))
            entry.bind("<FocusOut>", lambda e, n=name: self._show_combo(n))
            self.entries[name] = entry
            ttk.Button(box, text="Clear", width=6, command=lambda n=name: self._set_combo(n, "")).grid(
                row=row, column=2)
            self._show_combo(name)
        self._held = set()

        # --- Behaviour
        box = ttk.LabelFrame(f, text="Behavior", padding=10)
        box.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        box.columnconfigure(1, weight=1)
        self.on_lock = self._choice(box, 0, "When the PC locks", AWAY_ACTIONS, cfg["on_lock"])
        self.on_sleep = self._choice(box, 1, "When the PC sleeps", AWAY_ACTIONS, cfg["on_sleep"])
        ttk.Label(box, text="Dim to (%)").grid(row=2, column=0, sticky="w", pady=2)
        self.dim_level = tk.IntVar(value=cfg["dim_level"])
        ttk.Spinbox(box, from_=MIN_DIMMING, to=100, increment=5, width=6, textvariable=self.dim_level).grid(
            row=2, column=1, sticky="w", padx=8)
        self.restore = tk.BooleanVar(value=cfg["restore_on_return"])
        ttk.Checkbutton(box, text="Restore the light when I'm back", variable=self.restore).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(2, 8))
        ttk.Label(box, text="Brightness step (%)").grid(row=4, column=0, sticky="w", pady=2)
        self.step = tk.IntVar(value=cfg["brightness_step"])
        ttk.Spinbox(box, from_=1, to=50, width=6, textvariable=self.step).grid(row=4, column=1, sticky="w", padx=8)
        self.left_click = self._choice(box, 5, "Tray icon click", CLICK_ACTIONS, cfg["left_click"])
        self.startup = tk.BooleanVar(value=winsys.is_startup_enabled())
        ttk.Checkbutton(box, text="Launch at Windows startup", variable=self.startup).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(8, 0))

        # --- Buttons
        buttons = ttk.Frame(f)
        buttons.grid(row=3, column=0, sticky="ew", pady=(14, 0))
        ttk.Button(buttons, text="Open data folder", command=lambda: os.startfile(DATA_DIR)).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self.close).pack(side="right")
        ttk.Button(buttons, text="Save", command=self.save).pack(side="right", padx=(0, 6))

    # ----- helpers

    def _choice(self, parent, row, label, options, current):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=2)
        box = ttk.Combobox(parent, state="readonly", width=20, values=[t for _, t in options])
        box.current([k for k, _ in options].index(current) if current in dict(options) else 0)
        box.grid(row=row, column=1, sticky="w", padx=8, pady=2)
        box.options = options
        return box

    @staticmethod
    def _choice_value(box):
        return box.options[box.current()][0]

    def _mac_text(self):
        return f"MAC {self.mac}" if self.mac else "MAC not known yet"

    def _find(self):
        self.find_btn.config(state="disabled")
        self.bulb_status.config(text="Searching the network…")
        fut = self.app.bulb.discover()
        fut.add_done_callback(lambda f: self.ui.post(self._found, f))

    def _found(self, fut):
        if not self.winfo_exists():
            return
        self.find_btn.config(state="normal")
        try:
            bulbs = fut.result()
        except Exception as e:
            self.bulb_status.config(text=f"Search failed: {e}")
            return
        if not bulbs:
            self.bulb_status.config(text="No bulbs answered. Is the bulb powered and on this Wi-Fi?")
            return
        self.found = dict(bulbs)
        self.ip_box.config(values=[ip for ip, _ in bulbs])
        pick = next((b for b in bulbs if b[1] == self.mac), bulbs[0])
        self.ip.set(pick[0])
        self.mac = pick[1]
        n = len(bulbs)
        self.bulb_status.config(text=f"Found {n} bulb{'s' if n > 1 else ''}. {self._mac_text()}")

    def _ip_picked(self):
        self.mac = self.found.get(self.ip.get(), self.mac)
        self.bulb_status.config(text=self._mac_text())

    def _show_combo(self, name):
        entry = self.entries[name]
        entry.delete(0, "end")
        entry.insert(0, hotkeys.display(self.combos.get(name, "")) if self.combos.get(name) else "(none)")

    def _set_combo(self, name, combo):
        self.combos[name] = combo
        self._show_combo(name)

    def _begin_record(self, name):
        self._held = set()
        entry = self.entries[name]
        entry.delete(0, "end")
        entry.insert(0, "Press a shortcut…")
        entry.select_range(0, "end")

    MODIFIER_KEYSYMS = {
        "Control_L": "ctrl", "Control_R": "ctrl", "Alt_L": "alt", "Alt_R": "alt",
        "Shift_L": "shift", "Shift_R": "shift", "Win_L": "cmd", "Win_R": "cmd",
    }

    def _record(self, event, name):
        mod = self.MODIFIER_KEYSYMS.get(event.keysym)
        mods = set(self._held)
        if event.state & 0x4:
            mods.add("ctrl")
        if event.state & 0x1:
            mods.add("shift")
        if event.state & 0x20000:
            mods.add("alt")
        entry = self.entries[name]
        if mod:
            self._held.add(mod)
            preview = "+".join(m.title() if m != "cmd" else "Win" for m in hotkeys.MODIFIER_ORDER
                               if m in mods | {mod})
            entry.delete(0, "end")
            entry.insert(0, preview + "+…")
            return "break"
        if not mods and event.keysym in ("BackSpace", "Delete"):
            self._set_combo(name, "")
            self.focus_set()
            return "break"
        if not mods and event.keysym in ("Escape", "Tab"):
            self._show_combo(name)
            self.focus_set()
            return "break"
        combo = hotkeys.format_combo(mods, event.keycode)  # Tk's keycode is the Windows VK code
        try:
            hotkeys.parse(combo)
        except ValueError as e:
            entry.delete(0, "end")
            entry.insert(0, str(e).split(":")[0].capitalize())
            return "break"
        self._set_combo(name, combo)
        self.focus_set()
        return "break"

    def _release(self, event, name):
        mod = self.MODIFIER_KEYSYMS.get(event.keysym)
        if mod:
            self._held.discard(mod)
        return "break"

    def save(self):
        ip = self.ip.get().strip()
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            messagebox.showerror(APP_NAME, f"'{ip}' is not a valid IP address.", parent=self)
            return
        seen = {}
        for name, combo in self.combos.items():
            if not combo:
                continue
            try:
                key = hotkeys.parse(combo)
            except ValueError as e:
                messagebox.showerror(APP_NAME, f"{HOTKEY_LABELS[name]}: {e}", parent=self)
                return
            if key in seen:
                messagebox.showerror(APP_NAME, f"{HOTKEY_LABELS[name]} and {HOTKEY_LABELS[seen[key]]} "
                                               f"use the same shortcut.", parent=self)
                return
            seen[key] = name
        try:
            values = {
                "ip": ip,
                "mac": self.mac if ip == self.app.config["ip"] or ip in self.found else "",
                "hotkeys": self.combos,
                "on_lock": self._choice_value(self.on_lock),
                "on_sleep": self._choice_value(self.on_sleep),
                "dim_level": max(MIN_DIMMING, min(100, int(self.dim_level.get()))),
                "restore_on_return": bool(self.restore.get()),
                "brightness_step": max(1, min(50, int(self.step.get()))),
                "left_click": self._choice_value(self.left_click),
            }
        except (tk.TclError, ValueError):
            messagebox.showerror(APP_NAME, "Dim level and brightness step must be numbers.", parent=self)
            return
        try:
            winsys.set_startup(self.startup.get())
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Couldn't change the startup setting: {e}", parent=self)
        self.app.apply_settings(values)
        self.close()

    def close(self):
        self.app.hotkeys.paused = False
        self.destroy()
        if self.ui.panel is not None:
            self.ui.panel.hint.config(text=self.ui.panel._hotkey_hint())

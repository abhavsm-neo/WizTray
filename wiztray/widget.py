"""Desktop widget: a small card pinned to the desktop layer, behind all app windows.

It never takes focus or rises above other windows, so it can't get in the way of
games or full-screen apps; it's visible on the bare desktop and after Win+D.
Everything is drawn on one Canvas in logical (96-DPI) coordinates scaled by self.s.

Double-clicking the card's background collapses it to a small glowing orb (and back).
The position saved in the config is always the full card's top-left corner; the orb
sits where the card's bulb would be, so collapsing and expanding keep the bulb in place.
"""

import ctypes
import logging
import math
import time
import tkinter as tk

from . import winsys
from .bulb import COLOR_PRESETS, MIN_DIMMING, kelvin_to_rgb
from .ui import Throttle, _hex

log = logging.getLogger(__name__)

W, H = 300, 128
ORB = 68
BG = (30, 30, 35)
BORDER = (58, 58, 66)
TEXT = (234, 234, 238)
MUTED = (140, 140, 152)
TRACK = (62, 62, 72)
OFF_FILL = (56, 56, 64)
OFF_SLIDER = (112, 112, 124)
OFF_KNOB = (170, 170, 180)
ERROR = (240, 112, 112)

BULB_C, BULB_R = (54, 64), 30
SLIDER_X0, SLIDER_X1, SLIDER_Y = 108, 280, 62
SWATCH_Y, SWATCH_X0, SWATCH_GAP, SWATCH_R = 102, 114, 26, 9
MENU_C = (278, 24)

FADE_SECONDS = 0.3
WHEEL_BRIGHTNESS = 5   # % per wheel notch
WHEEL_KELVIN = 250     # K per wheel notch with Shift held
DRAG_THRESHOLD = 4     # px the orb must move before a press counts as a drag
SCALES = [75, 100, 125, 150]
OPACITIES = [100, 90, 80, 70]

_colors = dict(COLOR_PRESETS)
SWATCHES = [
    ("Warm white", "temp", 2700), ("Cool white", "temp", 6500),
    ("Red", "rgb", _colors["Red"]), ("Orange", "rgb", _colors["Orange"]),
    ("Green", "rgb", _colors["Green"]), ("Blue", "rgb", _colors["Blue"]),
    ("Purple", "rgb", _colors["Purple"]),
]


def mix(a, b, t):
    return tuple(int(round(x + (y - x) * t)) for x, y in zip(a, b))


class DesktopWidget(tk.Toplevel):
    def __init__(self, ui):
        super().__init__(ui.root)
        self.ui = ui
        self.app = ui.app
        self.bulb = ui.app.bulb
        self.overrideredirect(True)
        self.dpi = self.winfo_fpixels("1i") / 96.0
        self.s = self.dpi * self.cfg.get("scale", 100) / 100.0
        self.compact = bool(self.cfg.get("compact"))
        self.canvas = tk.Canvas(self, bg=_hex(BG), highlightthickness=0, bd=0)
        self.canvas.pack()

        self.hwnd = None
        self.owner = None
        self._drag = None          # "slider", ("press", ...) for a possible orb drag, or ("move", dx, dy)
        self._slider_value = None  # value shown while dragging, before the bulb confirms
        self._hover = None
        self._click_job = None     # pending single-click on the orb (waits to rule out a double-click)
        self._send_brightness = Throttle(self, lambda v: self.app.act(self.bulb.set_brightness, v))
        # What's on screen, eased toward the bulb's state: (color, glow 0..1, brightness %).
        self._shown = self._targets()
        self._anim = None          # (from, to, start time)
        self._anim_job = None

        c = self.canvas
        c.bind("<ButtonPress-1>", self._press)
        c.bind("<Double-Button-1>", self._double)
        c.bind("<B1-Motion>", self._motion)
        c.bind("<ButtonRelease-1>", self._release)
        c.bind("<Button-3>", lambda e: self._menu(e.x_root, e.y_root))
        c.bind("<MouseWheel>", self._wheel)
        c.bind("<Motion>", self._hover_at)
        c.bind("<Leave>", lambda e: self._set_hover(None))

        self._card_pos = self._initial_position()
        self._layout()
        self.attributes("-alpha", self.cfg.get("opacity", 100) / 100.0)
        self.draw()
        self.after(50, self._pin)

    @property
    def cfg(self):
        return self.app.config["widget"]

    def _save(self, **values):
        self.app.config.update({"widget": dict(self.cfg, **values)})

    def px(self, v):
        return int(round(v * self.s))

    # ----- placement -----------------------------------------------------------

    def _initial_position(self):
        x, y = self.cfg.get("x"), self.cfg.get("y")
        left, top, right, bottom = winsys.virtual_screen()
        if x is None or y is None or not (left <= x <= right - 40 and top <= y <= bottom - 40):
            wl, wt, wr, _ = winsys.work_area()
            x, y = wr - self.px(W) - self.px(24), wt + self.px(24)
        return x, y

    def _orb_offset(self):
        """Where the orb sits relative to the card: on top of the card's bulb."""
        return self.px(BULB_C[0] - ORB / 2), self.px(BULB_C[1] - ORB / 2)

    def _layout(self):
        x, y = self._card_pos
        if self.compact:
            w = h = self.px(ORB)
            ox, oy = self._orb_offset()
            x, y = x + ox, y + oy
        else:
            w, h = self.px(W), self.px(H)
        self.canvas.config(width=w, height=h)
        self.geometry(f"{w}x{h}+{x}+{y}")
        if self.hwnd:
            # Tk applies geometry lazily and can drop the move when it happens inside an
            # event handler (e.g. double-click to collapse), so place the window directly too.
            winsys.place_window(self.hwnd, x, y, w, h)

    def _remember_position(self):
        x, y = winsys.window_pos(self.hwnd)
        if self.compact:
            ox, oy = self._orb_offset()
            x, y = x - ox, y - oy
        self._card_pos = (x, y)
        self._save(x=x, y=y)

    def _pin(self):
        self.update_idletasks()
        self.hwnd = winsys.toplevel_hwnd(self.winfo_id())
        self.owner = winsys.pin_to_desktop(self.hwnd)
        winsys.style_card(self.hwnd, BORDER)
        self.after(5000, self._check_pin)

    def _check_pin(self):
        # Explorer restarts recreate the desktop window; re-attach when that happens.
        if not winsys.is_pinned(self.hwnd, self.owner):
            log.info("Re-pinning widget to the desktop")
            self.owner = winsys.pin_to_desktop(self.hwnd)
        self.after(5000, self._check_pin)

    # ----- modes and options ---------------------------------------------------

    def set_compact(self, compact):
        if compact == self.compact:
            return
        self.compact = compact
        self._save(compact=compact)
        self._hover = None
        self._layout()
        self.draw()

    def set_scale(self, scale):
        self._save(scale=scale)
        self.s = self.dpi * scale / 100.0
        self._layout()
        self.draw()

    def set_opacity(self, opacity):
        self._save(opacity=opacity)
        self.attributes("-alpha", opacity / 100.0)
        if self.hwnd:
            # Tk rewrites the extended style for transparency; put the desktop-layer flags back.
            self.owner = winsys.pin_to_desktop(self.hwnd)

    # ----- animation -------------------------------------------------------------

    def _targets(self):
        b = self.bulb
        on = b.is_on
        return (b.color_hint() if on else OFF_FILL), (1.0 if on else 0.0), float(b.state.get("dimming", 100))

    def sync(self):
        target = self._targets()
        if target == (self._anim[1] if self._anim else self._shown):
            self.draw()  # nothing to fade, but the status text may have changed
            return
        self._anim = (self._shown, target, time.perf_counter())
        if self._anim_job is None:
            self._tick()

    def _tick(self):
        start, end, t0 = self._anim
        t = min(1.0, (time.perf_counter() - t0) / FADE_SECONDS)
        k = 1 - (1 - t) ** 3  # ease out
        self._shown = (mix(start[0], end[0], k), start[1] + (end[1] - start[1]) * k,
                       start[2] + (end[2] - start[2]) * k)
        self.draw()
        if t < 1:
            self._anim_job = self.after(16, self._tick)
        else:
            self._shown, self._anim, self._anim_job = end, None, None

    # ----- drawing ---------------------------------------------------------------

    def _circle(self, cx, cy, r, **kw):
        if "width" in kw:
            kw["width"] = max(1, self.px(kw["width"]))
        return self.canvas.create_oval(self.px(cx - r), self.px(cy - r), self.px(cx + r), self.px(cy + r), **kw)

    def _line(self, x0, y0, x1, y1, color, width):
        self.canvas.create_line(self.px(x0), self.px(y0), self.px(x1), self.px(y1), fill=_hex(color),
                                width=max(1, self.px(width)), capstyle="round")

    def _bulb_geometry(self):
        """(center x, center y, radius, glow radius) in logical units for the current mode."""
        if self.compact:
            return ORB / 2, ORB / 2, 23, 33
        return BULB_C[0], BULB_C[1], BULB_R, 48

    def draw(self):
        self.canvas.delete("all")
        self._draw_bulb()
        if not self.compact:
            self._draw_card()

    def _draw_bulb(self):
        color, glow, _ = self._shown
        cx, cy, r, outer = self._bulb_geometry()
        hover = self._hover == "bulb"
        rings = 12
        for i in range(rings):  # many thin rings read as a smooth glow
            ring_r = outer - (outer - r - 1) * i / (rings - 1)
            t = (0.05 + 0.45 * (i / (rings - 1)) ** 1.6) * glow
            self._circle(cx, cy, ring_r, fill=_hex(mix(BG, color, t)), outline="")
        if glow < 0.5:
            self._circle(cx, cy, r, fill=_hex(color), outline=_hex(BORDER), width=1.5)
        else:
            self._circle(cx, cy, r, fill=_hex(color), outline="")
            if hover:
                self._circle(cx, cy, r + 1, outline=_hex(mix(color, (255, 255, 255), 0.5)), width=1.5)
        off_glyph = TEXT if hover else MUTED
        glyph = mix(off_glyph, mix(color, (0, 0, 0), 0.6), glow)
        g = r / BULB_R  # power symbol scales with the bulb
        self.canvas.create_arc(self.px(cx - 11 * g), self.px(cy - 10 * g), self.px(cx + 11 * g),
                               self.px(cy + 12 * g), start=125, extent=290, style="arc",
                               outline=_hex(glyph), width=max(1, self.px(2.6 * g)))
        self._line(cx, cy - 14 * g, cx, cy - 1 * g, glyph, 2.6 * g)

    def _draw_card(self):
        c = self.canvas
        b = self.bulb
        color, glow, shown_value = self._shown

        # Status line (or the name of the hovered swatch).
        if isinstance(self._hover, tuple):
            text, fg = SWATCHES[self._hover[1]][0], TEXT
        else:
            text = b.describe()
            fg = ERROR if b.online is False else TEXT
        c.create_text(self.px(SLIDER_X0 - 4), self.px(24), text=text, anchor="w", fill=_hex(fg),
                      font=("Segoe UI Semibold", -self.px(13)))
        dot = TEXT if self._hover == "menu" else MUTED
        for dx in (-6, 0, 6):
            self._circle(MENU_C[0] + dx, MENU_C[1], 1.7, fill=_hex(dot), outline="")

        # Brightness slider.
        value = self._slider_value if self._slider_value is not None else shown_value
        frac = (value - MIN_DIMMING) / (100 - MIN_DIMMING)
        xv = SLIDER_X0 + (SLIDER_X1 - SLIDER_X0) * frac
        self._line(SLIDER_X0, SLIDER_Y, SLIDER_X1, SLIDER_Y, TRACK, 6)
        self._line(SLIDER_X0, SLIDER_Y, xv, SLIDER_Y, mix(OFF_SLIDER, color, glow), 6)
        knob = 9 if self._hover == "slider" or self._drag == "slider" else 8
        self._circle(xv, SLIDER_Y, knob, fill=_hex(mix(OFF_KNOB, TEXT, glow)), outline="")

        # Preset swatches; the active one gets a ring.
        for i, (_, kind, val) in enumerate(SWATCHES):
            x = SWATCH_X0 + i * SWATCH_GAP
            rgb = kelvin_to_rgb(val) if kind == "temp" else val
            if self._swatch_active(kind, val):
                self._circle(x, SWATCH_Y, SWATCH_R + 4, outline=_hex(TEXT), width=1.5)
            elif self._hover == ("swatch", i):
                self._circle(x, SWATCH_Y, SWATCH_R + 4, outline=_hex(MUTED), width=1.5)
            self._circle(x, SWATCH_Y, SWATCH_R, fill=_hex(rgb), outline="")

    def _swatch_active(self, kind, val):
        s = self.bulb.state
        if not self.bulb.is_on or s.get("sceneId"):
            return False
        if kind == "temp":
            return s.get("temp") == val
        return "r" in s and (s["r"], s["g"], s["b"]) == tuple(val)

    # ----- interaction -------------------------------------------------------------

    def _region(self, e):
        if self.compact:
            return "bulb"
        x, y = e.x / self.s, e.y / self.s
        if math.hypot(x - BULB_C[0], y - BULB_C[1]) <= BULB_R + 4:
            return "bulb"
        if math.hypot(x - MENU_C[0], y - MENU_C[1]) <= 12:
            return "menu"
        if SLIDER_X0 - 10 <= x <= SLIDER_X1 + 10 and SLIDER_Y - 14 <= y <= SLIDER_Y + 14:
            return "slider"
        for i in range(len(SWATCHES)):
            if math.hypot(x - (SWATCH_X0 + i * SWATCH_GAP), y - SWATCH_Y) <= SWATCH_R + 4:
                return ("swatch", i)
        return None

    def _set_hover(self, region):
        if region != self._hover:
            self._hover = region
            self.canvas.config(cursor="hand2" if region else ("arrow" if self.cfg.get("locked") else "fleur"))
            self.draw()

    def _hover_at(self, e):
        if self._drag is None:
            self._set_hover(self._region(e))

    def _slider_at(self, e):
        frac = (e.x / self.s - SLIDER_X0) / (SLIDER_X1 - SLIDER_X0)
        value = int(round(MIN_DIMMING + max(0.0, min(1.0, frac)) * (100 - MIN_DIMMING)))
        self._slider_value = value
        self._send_brightness(value)
        self.draw()

    def _start_move(self):
        cx, cy = winsys.cursor_pos()
        wx, wy = winsys.window_pos(self.hwnd)
        return cx - wx, cy - wy

    def _press(self, e):
        if not self.hwnd:
            return
        if self.compact:
            # Could be a click (toggle), a double-click (expand) or a drag (move); decide later.
            self._drag = ("press", *self._start_move(), *winsys.cursor_pos())
            return
        region = self._region(e)
        act = self.app.act
        if region == "bulb":
            act(self.bulb.toggle)
        elif region == "menu":
            self._menu(e.x_root, e.y_root)
        elif region == "slider":
            self._drag = "slider"
            self._slider_at(e)
        elif isinstance(region, tuple):
            _, kind, val = SWATCHES[region[1]]
            if kind == "temp":
                act(self.bulb.set_temp, val)
            else:
                act(self.bulb.set_rgb, *val)
        elif not self.cfg.get("locked"):
            self._drag = ("move", *self._start_move())

    def _double(self, e):
        if self.compact:
            if self._click_job:
                self.after_cancel(self._click_job)
                self._click_job = None
            self.set_compact(False)
        elif self._region(e) is None:
            self.set_compact(True)
        else:
            self._press(e)  # a fast second click on a control is just another click

    def _motion(self, e):
        if self._drag == "slider":
            self._slider_at(e)
            return
        if isinstance(self._drag, tuple) and self._drag[0] == "press":
            _, dx, dy, px0, py0 = self._drag
            cx, cy = winsys.cursor_pos()
            if self.cfg.get("locked") or max(abs(cx - px0), abs(cy - py0)) < DRAG_THRESHOLD:
                return
            self._drag = ("move", dx, dy)
        if isinstance(self._drag, tuple) and self._drag[0] == "move":
            # Use the live cursor rather than the (possibly stale) event coordinates.
            _, dx, dy = self._drag
            cx, cy = winsys.cursor_pos()
            winsys.move_window(self.hwnd, cx - dx, cy - dy)

    def _release(self, e):
        drag, self._drag = self._drag, None
        if self.hwnd:
            self.after(10, lambda: winsys.send_to_bottom(self.hwnd))
        if drag == "slider":
            # Keep showing the dragged value until the bulb's own state catches up.
            self.after(400, self._end_slider)
        elif isinstance(drag, tuple) and drag[0] == "move":
            self._remember_position()
        elif isinstance(drag, tuple) and drag[0] == "press":
            # Wait out the double-click time so a double-click expands without toggling.
            self._click_job = self.after(ctypes.windll.user32.GetDoubleClickTime(), self._orb_click)

    def _orb_click(self):
        self._click_job = None
        self.app.act(self.bulb.toggle)

    def _end_slider(self):
        if self._drag != "slider":
            self._slider_value = None
            self.draw()

    def _wheel(self, e):
        steps = int(e.delta / 120) or (1 if e.delta > 0 else -1)
        if e.state & 0x1:  # Shift: warmer (down) / cooler (up) white
            self.app.act(self.bulb.step_temp, steps * WHEEL_KELVIN)
        else:
            self.app.act(self.bulb.step_brightness, steps * WHEEL_BRIGHTNESS)

    def _menu(self, x, y):
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="Control panel…", command=self.ui.show_panel)
        menu.add_command(label="Pick a color…", command=self.ui.pick_color)
        menu.add_separator()
        menu.add_command(label="Expand to card" if self.compact else "Collapse to orb",
                         command=lambda: self.set_compact(not self.compact))

        scale = tk.IntVar(value=self.cfg.get("scale", 100))
        sizes = tk.Menu(menu, tearoff=0)
        for value in SCALES:
            sizes.add_radiobutton(label=f"{value}%", value=value, variable=scale,
                                  command=lambda v=value: self.set_scale(v))
        menu.add_cascade(label="Size", menu=sizes)

        opacity = tk.IntVar(value=self.cfg.get("opacity", 100))
        opacities = tk.Menu(menu, tearoff=0)
        for value in OPACITIES:
            opacities.add_radiobutton(label="Solid" if value == 100 else f"{value}%", value=value,
                                      variable=opacity, command=lambda v=value: self.set_opacity(v))
        menu.add_cascade(label="Opacity", menu=opacities)

        locked = tk.BooleanVar(value=bool(self.cfg.get("locked")))
        menu.add_checkbutton(label="Lock position", variable=locked,
                             command=lambda: self._set_locked(locked.get()))
        menu.add_separator()
        menu.add_command(label="Hide widget", command=lambda: self.app.set_widget_enabled(False))
        # Keep the variables alive while the menu is open.
        menu._vars = (scale, opacity, locked)
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _set_locked(self, locked):
        self._save(locked=locked)
        self._set_hover(None)

"""Windows plumbing: launch-at-startup, single instance, lock/sleep notifications."""

import ctypes
import logging
import os
import subprocess
import sys
import tempfile
import threading
import winreg
from ctypes import wintypes

from . import APP_ID

log = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
TASK_NAME = APP_ID
BACKGROUND_ARG = "--background"
CREATE_NO_WINDOW = 0x08000000


# ----- launch at startup -----------------------------------------------------
#
# A scheduled task rather than a Run key: Run keys only fire at sign-in, and a laptop
# that just sleeps rarely signs in. The task also fires on unlock and on wake, so the
# app comes back if it ever died; IgnoreNew + the single-instance check make those
# extra triggers harmless while it's running.

def startup_target():
    """(command, arguments) that launch this app in the background."""
    if getattr(sys, "frozen", False):
        return sys.executable, BACKGROUND_ARG
    exe = sys.executable
    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(pythonw):
        exe = pythonw
    return exe, f'"{os.path.abspath(sys.argv[0])}" {BACKGROUND_ARG}'


def _xml_escape(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _task_xml():
    command, args = startup_target()
    user = _xml_escape(f"{os.environ.get('USERDOMAIN', '')}\{os.environ.get('USERNAME', '')}")
    wake_query = _xml_escape(
        '<QueryList><Query Id="0" Path="System"><Select Path="System">'
        "*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]"
        "</Select></Query></QueryList>")
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Starts WiZ Tray at sign-in, and again after unlock or wake if it isn't running.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId></LogonTrigger>
    <SessionStateChangeTrigger>
      <Enabled>true</Enabled><StateChange>SessionUnlock</StateChange><UserId>{user}</UserId>
    </SessionStateChangeTrigger>
    <EventTrigger>
      <Enabled>true</Enabled><Subscription>{wake_query}</Subscription><Delay>PT10S</Delay>
    </EventTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>false</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>4</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{_xml_escape(command)}</Command><Arguments>{_xml_escape(args)}</Arguments></Exec>
  </Actions>
</Task>
"""


def _schtasks(*args):
    return subprocess.run(["schtasks", *args], capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)


_startup_cache = None


def is_startup_enabled():
    global _startup_cache
    if _startup_cache is None:
        _startup_cache = _schtasks("/Query", "/TN", TASK_NAME).returncode == 0 or _run_key_exists()
    return _startup_cache


def set_startup(enabled):
    global _startup_cache
    _delete_run_key()  # older versions used the Run key
    if enabled:
        path = os.path.join(tempfile.gettempdir(), f"{APP_ID}-task.xml")
        with open(path, "w", encoding="utf-16") as f:
            f.write(_task_xml())
        try:
            result = _schtasks("/Create", "/TN", TASK_NAME, "/XML", path, "/F")
        finally:
            os.remove(path)
        if result.returncode != 0:
            # Some managed PCs block task creation; a Run key still covers sign-in.
            log.warning("schtasks failed (%s); falling back to the Run key", result.stderr.strip())
            command, args = startup_target()
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, APP_ID, 0, winreg.REG_SZ, f'"{command}" {args}')
    else:
        _schtasks("/Delete", "/TN", TASK_NAME, "/F")
    _startup_cache = enabled


def refresh_startup_path():
    """Re-register so the task points at this exe (it may have moved) and old Run keys migrate."""
    if is_startup_enabled():
        set_startup(True)


def _run_key_exists():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, APP_ID)
            return True
    except FileNotFoundError:
        return False


def _delete_run_key():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, APP_ID)
    except FileNotFoundError:
        pass


# ----- single instance -------------------------------------------------------

_mutex = None


def acquire_single_instance():
    global _mutex
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    _mutex = kernel32.CreateMutexW(None, False, f"Local\\{APP_ID}SingleInstance")
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


def activate_running_instance():
    """Ask the running instance to show its control panel."""
    hwnd = user32.FindWindowW(f"{APP_ID}SessionWatcher", None)
    if hwnd:
        user32.PostMessageW(hwnd, WM_ACTIVATE_APP, 0, 0)
    return bool(hwnd)


def set_dpi_aware():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


# ----- lock / sleep notifications --------------------------------------------

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_POWERBROADCAST = 0x0218
WM_WTSSESSION_CHANGE = 0x02B1
WM_ACTIVATE_APP = 0x8001  # WM_APP + 1: sent by a second launch
PBT_APMSUSPEND = 0x4
PBT_APMRESUMESUSPEND = 0x7
PBT_APMRESUMEAUTOMATIC = 0x12
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8
NOTIFY_FOR_THIS_SESSION = 0

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DestroyWindow.argtypes = [wintypes.HWND]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
wtsapi32.WTSRegisterSessionNotification.argtypes = [wintypes.HWND, wintypes.DWORD]
wtsapi32.WTSUnRegisterSessionNotification.argtypes = [wintypes.HWND]


class SessionWatcher:
    """Hidden window that receives lock/unlock and suspend/resume notifications.

    The callback receives one of "lock", "unlock", "suspend", "resume" and runs on
    the watcher thread. For "suspend" Windows only waits about two seconds, so
    the callback should finish quickly.
    """

    def __init__(self, callback):
        self._callback = callback
        self._hwnd = None
        self._wndproc = WNDPROC(self._proc)  # keep a reference so it isn't collected
        self._thread = threading.Thread(target=self._run, name="session-watcher", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)

    def _emit(self, event):
        try:
            self._callback(event)
        except Exception:
            log.exception("Session event handler failed for %s", event)

    def _proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_WTSSESSION_CHANGE:
            if wparam == WTS_SESSION_LOCK:
                self._emit("lock")
            elif wparam == WTS_SESSION_UNLOCK:
                self._emit("unlock")
            return 0
        if msg == WM_POWERBROADCAST:
            if wparam == PBT_APMSUSPEND:
                self._emit("suspend")
            elif wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                # Both arrive on a user-initiated wake; the handler should be idempotent.
                self._emit("resume")
            return 1
        if msg == WM_ACTIVATE_APP:
            self._emit("activate")
            return 0
        if msg == WM_CLOSE:
            wtsapi32.WTSUnRegisterSessionNotification(hwnd)
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run(self):
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinst
        wc.lpszClassName = f"{APP_ID}SessionWatcher"
        if not user32.RegisterClassW(ctypes.byref(wc)):
            log.error("RegisterClassW failed: %s", ctypes.get_last_error())
            return
        # A hidden top-level window (not HWND_MESSAGE): message-only windows don't
        # receive broadcasts such as WM_POWERBROADCAST.
        self._hwnd = user32.CreateWindowExW(0, wc.lpszClassName, APP_ID, 0, 0, 0, 0, 0,
                                            None, None, hinst, None)
        if not self._hwnd:
            log.error("CreateWindowExW failed: %s", ctypes.get_last_error())
            return
        if not wtsapi32.WTSRegisterSessionNotification(self._hwnd, NOTIFY_FOR_THIS_SESSION):
            log.warning("WTSRegisterSessionNotification failed: %s", ctypes.get_last_error())
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))


def work_area():
    """(left, top, right, bottom) of the primary monitor, excluding the taskbar."""
    rect = wintypes.RECT()
    if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
        return rect.left, rect.top, rect.right, rect.bottom
    return 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def message_box(text, title, error=False):
    user32.MessageBoxW(None, text, title, 0x10 if error else 0x40)  # MB_ICONERROR / MB_ICONINFORMATION


# ----- desktop widget pinning ------------------------------------------------

GWL_EXSTYLE = -20
GWLP_HWNDPARENT = -8
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000
HWND_BOTTOM = 1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x1, 0x2, 0x4, 0x10, 0x20
GA_ROOT = 2

user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowExW.restype = wintypes.HWND
user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.IsWindow.argtypes = [wintypes.HWND]


def desktop_window():
    """The window hosting the desktop icons: Progman, or a WorkerW after wallpaper slideshows etc."""
    progman = user32.FindWindowW("Progman", None)
    if user32.FindWindowExW(progman, None, "SHELLDLL_DefView", None):
        return progman
    worker = None
    while True:
        worker = user32.FindWindowExW(None, worker, "WorkerW", None)
        if not worker:
            return progman
        if user32.FindWindowExW(worker, None, "SHELLDLL_DefView", None):
            return worker


def toplevel_hwnd(widget_id):
    return user32.GetAncestor(widget_id, GA_ROOT)


def pin_to_desktop(hwnd):
    """Keep a window just above the desktop: behind every app window, never in the taskbar
    or Alt+Tab, never takes focus, and still visible after Win+D. Returns the owner hwnd."""
    owner = desktop_window()
    # An owned window always sits above its owner, so owning it by the desktop keeps it on the
    # desktop layer; Show Desktop brings the desktop (and therefore the widget) forward.
    user32.SetWindowLongPtrW(hwnd, GWLP_HWNDPARENT, owner or 0)
    ex = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    ex = (ex | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE) & ~WS_EX_APPWINDOW
    user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex)
    user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED)
    return owner


def is_pinned(hwnd, owner):
    return bool(owner) and bool(user32.IsWindow(owner)) and \
        user32.GetWindowLongPtrW(hwnd, GWLP_HWNDPARENT) == owner


def style_card(hwnd, border_rgb):
    """Windows 11 rounded corners and a border matching the card. No-op on Windows 10."""
    try:
        dwm = ctypes.windll.dwmapi
        corner = ctypes.c_int(2)  # DWMWCP_ROUND
        dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 33, ctypes.byref(corner), 4)
        r, g, b = border_rgb
        colorref = ctypes.c_uint(r | (g << 8) | (b << 16))
        dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 34, ctypes.byref(colorref), 4)
    except (AttributeError, OSError):
        pass


def virtual_screen():
    """(left, top, right, bottom) spanning all monitors."""
    x, y = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
    return x, y, x + user32.GetSystemMetrics(78), y + user32.GetSystemMetrics(79)


def send_to_bottom(hwnd):
    """Drop a pinned window back to the desktop layer (clicking it can activate and raise it)."""
    user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


def cursor_pos():
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def window_pos(hwnd):
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top


def move_window(hwnd, x, y):
    """Move immediately. Tk's geometry() defers the move to an idle callback and redoes
    layout each time, which makes dragging lag far behind the cursor."""
    user32.SetWindowPos(hwnd, None, x, y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)


def place_window(hwnd, x, y, w, h):
    user32.SetWindowPos(hwnd, None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)

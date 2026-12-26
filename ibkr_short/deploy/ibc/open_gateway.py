#!/usr/bin/env python3
"""Desktop launcher for the IB Gateway that runs under IBC (systemd user unit ibgateway.service).

Why this exists
    IBC renames IB's own start script (~/Jts/ibgateway/<version>/ibgateway -> ibgateway1) so that nothing can start a
    second Gateway outside IBC. That leaves IB's stock desktop icon and app-menu entry dead: clicking them does
    nothing. The icons point here instead.

What it does
    * Gateway not running -> starts ibgateway.service (IBC logs in by itself) and waits for the window.
    * Gateway running     -> brings its main window to the front.
    * Either way          -> closes the "Login Messages" window. After a full login it only shows IBKR's web login
                             page and covers the Gateway, which looks as if the Gateway were logged out.

What it never does
    It does not touch orders, the bots, the stored login or any Gateway setting, and it closes no other window:
    closing the Gateway's main window shuts the Gateway down.

Standard library only (libX11 through ctypes). Needs an X11 session (this PC runs GNOME on Xorg).

Usage
    open_gateway.py             open / bring to front (what the icons run)
    open_gateway.py --wait N    the same, and keep watching up to N seconds for the login page to appear
    open_gateway.py --list      print the Gateway windows and exit; changes nothing
"""
from __future__ import annotations

import ctypes as C
import ctypes.util
import os
import subprocess
import sys
import time
from dataclasses import dataclass

SERVICE = "ibgateway.service"
# Fixed binaries and arguments only: nothing here is built from outside input.
SYSTEMCTL = "/usr/bin/systemctl"
NOTIFY_SEND = "/usr/bin/notify-send"
ICON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ibgateway.png")

# WM_CLASS of the Gateway's windows: under IBC, and when IB's own launcher starts it.
GATEWAY_CLASSES = frozenset({"ibcalpha-ibc-IbcGateway", "install4j-ibgateway-GWClient"})
# The only windows this script may close. Never add "IBKR Gateway": closing the main window exits the Gateway.
CLOSABLE_TITLES = frozenset({"Login Messages"})

START_WAIT_S = 90   # after starting the service: how long to wait for the window and the login page
SETTLE_S = 30       # ...but stop this long after the first window if no login page has appeared
CLOSE_DELAY_S = 3   # a login page that has just appeared is left alone this long before it is closed

CLIENT_MESSAGE = 33
SUBSTRUCTURE_NOTIFY = 1 << 19
SUBSTRUCTURE_REDIRECT = 1 << 20
SOURCE_PAGER = 2    # EWMH source indication: a launcher acting for the user


class _XClientMessageEvent(C.Structure):
    _fields_ = [
        ("type", C.c_int),
        ("serial", C.c_ulong),
        ("send_event", C.c_int),
        ("display", C.c_void_p),
        ("window", C.c_ulong),
        ("message_type", C.c_ulong),
        ("format", C.c_int),
        ("l", C.c_long * 5),
    ]


class _XEvent(C.Union):
    _fields_ = [("xclient", _XClientMessageEvent), ("pad", C.c_long * 24)]


_ERROR_HANDLER = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_void_p)


class X11:
    """The few Xlib calls needed to list, close and activate windows."""

    def __init__(self) -> None:
        os.environ.setdefault("DISPLAY", ":0")
        gdm_auth = f"/run/user/{os.getuid()}/gdm/Xauthority"
        if "XAUTHORITY" not in os.environ and os.path.exists(gdm_auth):
            os.environ["XAUTHORITY"] = gdm_auth

        lib = C.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        lib.XOpenDisplay.argtypes = [C.c_char_p]
        lib.XOpenDisplay.restype = C.c_void_p
        lib.XDefaultRootWindow.argtypes = [C.c_void_p]
        lib.XDefaultRootWindow.restype = C.c_ulong
        lib.XInternAtom.argtypes = [C.c_void_p, C.c_char_p, C.c_int]
        lib.XInternAtom.restype = C.c_ulong
        lib.XGetWindowProperty.argtypes = [
            C.c_void_p, C.c_ulong, C.c_ulong, C.c_long, C.c_long, C.c_int, C.c_ulong,
            C.POINTER(C.c_ulong), C.POINTER(C.c_int), C.POINTER(C.c_ulong), C.POINTER(C.c_ulong),
            C.POINTER(C.c_void_p),
        ]
        lib.XGetWindowProperty.restype = C.c_int
        lib.XFree.argtypes = [C.c_void_p]
        lib.XSendEvent.argtypes = [C.c_void_p, C.c_ulong, C.c_int, C.c_long, C.POINTER(_XEvent)]
        lib.XSendEvent.restype = C.c_int
        lib.XSync.argtypes = [C.c_void_p, C.c_int]
        lib.XSetErrorHandler.argtypes = [_ERROR_HANDLER]
        lib.XSetErrorHandler.restype = C.c_void_p

        # Xlib's default handler exits the process on any error, e.g. when a window disappears between two calls.
        self._on_error = _ERROR_HANDLER(lambda _display, _event: 0)
        lib.XSetErrorHandler(self._on_error)

        self._lib = lib
        self._dpy = lib.XOpenDisplay(None)
        if not self._dpy:
            raise RuntimeError("cannot open the X display")
        self.root = lib.XDefaultRootWindow(self._dpy)
        self._atoms: dict[str, int] = {}

    def atom(self, name: str) -> int:
        if name not in self._atoms:
            self._atoms[name] = self._lib.XInternAtom(self._dpy, name.encode(), False)
        return self._atoms[name]

    def _prop(self, win: int, name: str) -> tuple[int, bytes]:
        actual_type, fmt = C.c_ulong(), C.c_int()
        count, left = C.c_ulong(), C.c_ulong()
        data = C.c_void_p()
        status = self._lib.XGetWindowProperty(
            self._dpy, win, self.atom(name), 0, 1 << 16, False, 0,
            C.byref(actual_type), C.byref(fmt), C.byref(count), C.byref(left), C.byref(data),
        )
        if status != 0 or not data.value:
            return 0, b""
        try:
            # Format-32 properties arrive as C longs, which are 8 bytes on 64-bit.
            item = C.sizeof(C.c_long) if fmt.value == 32 else fmt.value // 8
            return fmt.value, C.string_at(data.value, count.value * item)
        finally:
            self._lib.XFree(data)

    def longs(self, win: int, name: str) -> list[int]:
        fmt, raw = self._prop(win, name)
        if fmt != 32:
            return []
        return list((C.c_ulong * (len(raw) // C.sizeof(C.c_ulong))).from_buffer_copy(raw))

    def text(self, win: int, name: str) -> str:
        fmt, raw = self._prop(win, name)
        return raw.decode("utf-8", "replace") if fmt == 8 else ""

    def _send(self, target: int, win: int, message: str, mask: int, values: tuple[int, ...]) -> None:
        event = _XEvent()
        msg = event.xclient
        msg.type = CLIENT_MESSAGE
        msg.window = win
        msg.message_type = self.atom(message)
        msg.format = 32
        for i, value in enumerate(values):
            msg.l[i] = value
        self._lib.XSendEvent(self._dpy, target, False, mask, C.byref(event))
        self._lib.XSync(self._dpy, False)

    def close(self, win: int) -> bool:
        """Asks the window to close, exactly like its X button. Never kills anything."""
        if self.atom("WM_DELETE_WINDOW") not in self.longs(win, "WM_PROTOCOLS"):
            return False
        self._send(win, win, "WM_PROTOCOLS", 0, (self.atom("WM_DELETE_WINDOW"), 0))
        return True

    def activate(self, win: int) -> None:
        """Asks the window manager to raise and focus the window."""
        self._send(self.root, win, "_NET_ACTIVE_WINDOW",
                   SUBSTRUCTURE_NOTIFY | SUBSTRUCTURE_REDIRECT, (SOURCE_PAGER, 0, 0))


@dataclass(frozen=True)
class Win:
    id: int
    title: str
    dialog: bool
    resizable: bool
    parent: int


def gateway_windows(x: X11) -> list[Win]:
    """The Gateway's windows in stacking order, bottom first."""
    dialog_type = x.atom("_NET_WM_WINDOW_TYPE_DIALOG")
    resize_action = x.atom("_NET_WM_ACTION_RESIZE")
    wins = []
    for win in x.longs(x.root, "_NET_CLIENT_LIST_STACKING"):
        if not GATEWAY_CLASSES.intersection(x.text(win, "WM_CLASS").split("\0")):
            continue
        wins.append(Win(
            id=win,
            title=x.text(win, "_NET_WM_NAME") or x.text(win, "WM_NAME"),
            dialog=dialog_type in x.longs(win, "_NET_WM_WINDOW_TYPE"),
            resizable=resize_action in x.longs(win, "_NET_WM_ALLOWED_ACTIONS"),
            parent=(x.longs(win, "WM_TRANSIENT_FOR") or [0])[0],
        ))
    return wins


def main_window(wins: list[Win]) -> Win | None:
    """The Gateway's main window. The login window has the same title and can stay open behind it; unlike the main
    window it cannot be resized, and the Gateway's dialogs belong to the main window."""
    frames = [w for w in wins if not w.dialog]
    dialog_parents = {w.parent for w in wins if w.dialog}
    for wanted in (lambda w: w.id in dialog_parents, lambda w: w.resizable, lambda w: True):
        for win in reversed(frames):
            if wanted(win):
                return win
    return None


def tidy_and_raise(x: X11, wait_s: float) -> tuple[int, bool]:
    """Closes the login page if it is shown and raises the Gateway.

    Returns (login pages closed, whether a Gateway window was raised)."""
    deadline = time.monotonic() + wait_s
    first_window_at = None
    closed = 0
    while True:
        wins = gateway_windows(x)
        now = time.monotonic()
        if wins and first_window_at is None:
            first_window_at = now
        if any(w.title in CLOSABLE_TITLES for w in wins):
            if wait_s > 0:
                time.sleep(CLOSE_DELAY_S)
            closed = sum(1 for w in gateway_windows(x) if w.title in CLOSABLE_TITLES and x.close(w.id))
            break
        if now >= deadline or (first_window_at is not None and now - first_window_at >= SETTLE_S):
            break
        time.sleep(1.0)
    if closed:
        time.sleep(0.7)  # let the dialog go before reading the window stack again
    target = main_window(gateway_windows(x))
    if target is not None:
        x.activate(target.id)
    return closed, target is not None


def service_state() -> str:
    result = subprocess.run([SYSTEMCTL, "--user", "is-active", SERVICE],
                            capture_output=True, text=True, timeout=15, check=False)
    return result.stdout.strip() or "unknown"


def start_service() -> bool:
    # `restart` also cancels systemd's 60s RestartSec timer when the unit is in `activating (auto-restart)`.
    result = subprocess.run([SYSTEMCTL, "--user", "restart", SERVICE],
                            capture_output=True, text=True, timeout=60, check=False)
    if result.returncode != 0:
        print(f"systemctl restart {SERVICE} failed: {(result.stderr or result.stdout).strip()}", file=sys.stderr)
    return result.returncode == 0


def notify(title: str, body: str) -> None:
    try:
        subprocess.run([NOTIFY_SEND, "-a", "IB Gateway", "-i", ICON, title, body],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def main(argv: list[str]) -> int:
    wait_s = 0.0
    if "--wait" in argv:
        try:
            wait_s = max(0.0, min(600.0, float(argv[argv.index("--wait") + 1])))
        except (IndexError, ValueError):
            print(__doc__, file=sys.stderr)
            return 2
    elif argv and argv != ["--list"]:
        print(__doc__, file=sys.stderr)
        return 2

    try:
        x = X11()
    except (OSError, RuntimeError) as exc:
        print(f"open_gateway: {exc}", file=sys.stderr)
        return 1

    if argv == ["--list"]:
        print(f"{SERVICE}: {service_state()}")
        for win in gateway_windows(x):
            kind = "dialog" if win.dialog else ("main window" if win.resizable else "login window")
            print(f"  0x{win.id:x}  {kind:12s}  {win.title}")
        return 0

    if service_state() != "active":
        if not start_service():
            notify("IB Gateway did not start", f"Check: journalctl --user -u {SERVICE} -n 50")
            return 1
        notify("IB Gateway is starting", "It logs in by itself. The window appears in about 15 seconds.")
        wait_s = max(wait_s, START_WAIT_S)

    closed, raised = tidy_and_raise(x, wait_s)
    if not raised:
        notify("IB Gateway", "It is running, but its window is not up yet. Try again in a moment.")
        return 1
    print(f"open_gateway: raised the Gateway window; login pages closed: {closed}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

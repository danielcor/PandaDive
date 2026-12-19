"""Passive hotkeys on a separate X connection, independent of the panel's focus."""
import ctypes as c
import subprocess

from PyQt6.QtCore import QTimer


class KeyEvent(c.Structure):
    _fields_ = [("type", c.c_int), ("serial", c.c_ulong), ("send_event", c.c_int),
                ("display", c.c_void_p), ("window", c.c_ulong), ("root", c.c_ulong),
                ("subwindow", c.c_ulong), ("time", c.c_ulong), ("x", c.c_int),
                ("y", c.c_int), ("x_root", c.c_int), ("y_root", c.c_int),
                ("state", c.c_uint), ("keycode", c.c_uint), ("same_screen", c.c_int)]


class Shortcuts:
    def __init__(self, toggle, stop):
        self.lib = x = c.CDLL("libX11.so.6")
        ptr, window = c.c_void_p, c.c_ulong
        x.XOpenDisplay.restype = ptr
        x.XDefaultRootWindow.restype = window
        x.XSetErrorHandler.restype = ptr
        x.XSetErrorHandler.argtypes = [ptr]
        self.display = ptr(x.XOpenDisplay(None))
        if not self.display:
            raise RuntimeError("Cannot connect to X11.")
        self.root = window(x.XDefaultRootWindow(self.display))
        self.escape = x.XKeysymToKeycode(self.display, 0xff1b)
        self.toggle, self.stop = toggle, stop
        self.last = 0
        self.shortcut = ""
        for symbol, name in ((0x20, "Space"), (ord("p"), "P")):
            key = x.XKeysymToKeycode(self.display, symbol)
            if key and self.grab(key, 4 | 8):  # Control + Mod1
                self.toggle_key = key
                self.shortcut = "Ctrl + Alt + " + name
                break
        self.available = bool(self.shortcut)
        self.timer = QTimer()
        self.timer.timeout.connect(self.poll)
        self.timer.start(35)

    def grab(self, key, mask):
        failed = False

        @c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p)
        def handler(*_):
            nonlocal failed
            failed = True
            return 0

        previous = self.lib.XSetErrorHandler(handler)
        try:
            for locks in (0, 2, 16, 18):  # CapsLock and NumLock
                self.lib.XGrabKey(self.display, key, mask | locks, self.root, 0, 1, 1)
            self.lib.XSync(self.display, 0)
        finally:
            self.lib.XSetErrorHandler(previous)
        if failed:
            self.release(key)
        return not failed

    def release(self, key):
        self.lib.XUngrabKey(self.display, key, 1 << 15, self.root)
        self.lib.XFlush(self.display)

    def poll(self):
        buf = (c.c_long * 24)()
        while self.lib.XPending(self.display):
            self.lib.XNextEvent(self.display, c.byref(buf))
            event = KeyEvent.from_buffer(buf)
            if event.type != 2:
                continue
            if event.keycode == self.escape:
                self.stop()
            elif self.available and event.keycode == self.toggle_key and (event.time - self.last) % (1 << 32) > 250:
                self.last = event.time
                self.toggle()

    def held(self):
        root, child = c.c_ulong(), c.c_ulong()
        coords = [c.c_int() for _ in range(4)]
        mask = c.c_uint()
        ok = self.lib.XQueryPointer(self.display, self.root, c.byref(root), c.byref(child),
                                    *(c.byref(v) for v in coords), c.byref(mask))
        return not ok or bool(mask.value & ~18)

    def close(self):
        self.timer.stop()
        self.lib.XCloseDisplay(self.display)


def focus():
    try:
        return int(subprocess.check_output(["xdotool", "getwindowfocus", "-f"],
                                           stderr=subprocess.DEVNULL, timeout=1))
    except (subprocess.SubprocessError, OSError, ValueError):
        return 0


def on_screen(window, bounds):
    if window <= 1:
        return False
    try:
        raw = subprocess.check_output(["xdotool", "getwindowgeometry", "--shell", str(window)],
                                      stderr=subprocess.DEVNULL, timeout=1, text=True)
        rect = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
        x, y, w, h = bounds
        cx = int(rect["X"]) + int(rect["WIDTH"]) // 2
        cy = int(rect["Y"]) + int(rect["HEIGHT"]) // 2
        return x <= cx < x + w and y <= cy < y + h
    except (subprocess.SubprocessError, OSError, KeyError, ValueError):
        return False

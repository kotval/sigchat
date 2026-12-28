"""Hosted mode: Xous and sigchat as programs of this computer, with the screen in a window."""
import ctypes
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from ctypes import POINTER, byref, c_char_p, c_int, c_long, c_uint, c_ulong, c_void_p
from pathlib import Path

from device import DOWN, ENTER, F1, F3, MENU, RIGHT, UP, Device, Failed

HERE = Path(__file__).resolve().parent
KEYSYMS = {MENU: 0xFF50, UP: 0xFF52, RIGHT: 0xFF53, DOWN: 0xFF54, ENTER: 0xFF0D, F1: 0xFFBE, F3: 0xFFC0}
KEY_PRESS, KEY_RELEASE, SHIFT = 2, 3, 1


class KeyEvent(ctypes.Structure):
    _fields_ = [
        ("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p),
        ("window", c_ulong), ("root", c_ulong), ("subwindow", c_ulong), ("time", c_ulong),
        ("x", c_int), ("y", c_int), ("x_root", c_int), ("y_root", c_int),
        ("state", c_uint), ("keycode", c_uint), ("same_screen", c_int), ("pad", c_long * 24),
    ]


class Screen:
    """An X display: one that nobody sees, or with `show` the one that is there."""

    def __init__(self, show):
        self.server = None
        name = os.environ.get("DISPLAY")
        if not show:
            if not shutil.which("Xvfb"):
                raise Failed("missing: Xvfb (or use --show, and leave the windows alone)")
            reader, writer = os.pipe()
            self.server = subprocess.Popen(
                ["Xvfb", "-displayfd", str(writer), "-screen", "0", "1024x768x24", "-nolisten", "tcp"],
                pass_fds=[writer], stderr=subprocess.DEVNULL)
            os.close(writer)
            name = ":" + os.read(reader, 16).decode().strip()
        self.name = name
        self.x = x = ctypes.CDLL("libX11.so.6")
        x.XInitThreads()
        x.XOpenDisplay.restype, x.XOpenDisplay.argtypes = c_void_p, [c_char_p]
        x.XDefaultRootWindow.restype, x.XDefaultRootWindow.argtypes = c_ulong, [c_void_p]
        x.XQueryTree.argtypes = [c_void_p, c_ulong, POINTER(c_ulong), POINTER(c_ulong),
                                 POINTER(POINTER(c_ulong)), POINTER(c_uint)]
        x.XFetchName.argtypes = [c_void_p, c_ulong, POINTER(c_char_p)]
        x.XFree.argtypes = [c_void_p]
        x.XKeysymToKeycode.argtypes = [c_void_p, c_ulong]
        x.XSendEvent.argtypes = [c_void_p, c_ulong, c_int, c_long, c_void_p]
        x.XFlush.argtypes = [c_void_p]
        # A window may go away while the tree is read; Xlib would end the program for that.
        self.ignore = ctypes.CFUNCTYPE(c_int, c_void_p, c_void_p)(lambda *_: 0)
        x.XSetErrorHandler(self.ignore)
        self.display = x.XOpenDisplay((name or "").encode())
        if not self.display:
            raise Failed(f"cannot open the display {name}")
        self.root = x.XDefaultRootWindow(self.display)

    def windows(self, title, window=None):
        """The windows with this title, without the frames that a window manager puts around them."""
        window, found = window or self.root, []
        root, parent, count = c_ulong(), c_ulong(), c_uint()
        children = POINTER(c_ulong)()
        if self.x.XQueryTree(self.display, window, byref(root), byref(parent), byref(children), byref(count)):
            below = [children[i] for i in range(count.value)]
            if below:
                self.x.XFree(children)
            for child in below:
                found += self.windows(title, child)
        name = c_char_p()
        if self.x.XFetchName(self.display, window, byref(name)) and name.value:
            if name.value.decode(errors="replace") == title and not found:
                found.append(window)
            self.x.XFree(name)
        return found

    def press(self, window, keysym, state):
        """Sends a key to this window, whichever has the focus."""
        event = KeyEvent(send_event=1, display=self.display, window=window, root=self.root, same_screen=1,
                         state=state, keycode=self.x.XKeysymToKeycode(self.display, keysym))
        for kind, pause in ((KEY_PRESS, 0.05), (KEY_RELEASE, 0.02)):
            event.type = kind
            self.x.XSendEvent(self.display, window, 1, kind - 1, byref(event))
            self.x.XFlush(self.display)
            time.sleep(pause)

    def stop(self):
        if self.server:
            self.server.terminate()


class HostedDevice(Device):
    # One at a time: the window is asked for its keys only now and then.
    typed_at_once = 1
    patience = 0.2

    def __init__(self, name, out, show):
        super().__init__(name, out / "run")
        # The storage is a file at a path relative to the working directory.
        home = out / "run" / name
        shutil.rmtree(home, ignore_errors=True)
        (home / "kernel").mkdir(parents=True)
        (home / "tools/pddb-images").mkdir(parents=True)
        self.screen = Screen(show)
        before = set(self.screen.windows("Precursor"))
        # Empty, not missing: without it the window opens on the Wayland desktop, if there is one.
        environment = {**os.environ, "DISPLAY": self.screen.name, "WAYLAND_DISPLAY": "",
                       # No input method of a desktop, which an invisible display does not have
                       "XMODIFIERS": "@im=none"}
        # In a network of its own: the random numbers of hosted Xous are the same on every start, and two
        # devices would choose the same UDP port.
        alone = ["unshare", "--net", sys.executable, str(HERE / "chat.py"), "hosted-device", str(out / "run")]
        self.process = subprocess.Popen(
            alone + shlex.split((out / "hosted-command").read_text()), cwd=home / "kernel", env=environment,
            stdin=subprocess.DEVNULL, stdout=open(self.console, "wb"), stderr=subprocess.STDOUT,
            start_new_session=True)
        end = time.monotonic() + 60
        while not (new := set(self.screen.windows("Precursor")) - before):
            if time.monotonic() > end or not self.alive():
                raise Failed(f"{name}: no window, see run/{name}-console.log")
            time.sleep(0.2)
        # By then a window manager has moved it into its frame, and the frame is not taken for it.
        time.sleep(2)
        new = set(self.screen.windows("Precursor")) - before
        if len(new) != 1:
            raise Failed(f"{name}: {len(new)} new windows instead of one")
        self.window = new.pop()

    def alive(self):
        return self.process.poll() is None

    def clock(self):
        return time.monotonic()

    def press(self, key):
        text = key.decode()
        self.screen.press(self.window, KEYSYMS.get(key) or ord(text), SHIFT if text.isupper() else 0)

    def start(self):
        # Hosted mode asks for no PIN and uses the network and the clock of the computer.
        self.wait(r"chat::ui: (read dialogue|Dialogue created)", limit=300)
        self.sleep(3)

    def stop(self):
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.screen.stop()

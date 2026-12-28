"""What a device is to the test, whatever it runs on: keys to press and a log to read."""
import re
import threading
import time

# The bytes that stand for these keys on the serial line of a device
MENU, UP, DOWN, RIGHT, ENTER = b"\x1b[1~", b"\x1b[A", b"\x1b[B", b"\x1b[C", b"\r"
F1, F3 = b"\x11", b"\x13"
ECHO = {MENU: "2234", UP: "2191", DOWN: "2193", RIGHT: "2192"}
PANIC = re.compile(r"PANIC in PID|panicked at")


class Failed(Exception):
    pass


class Device:
    """Subclasses add alive, clock, press, start and stop."""

    # How many characters are typed before their echo is waited for; the queue of the input line is short.
    typed_at_once = 8
    # The part of each time limit that is allowed; they are meant for the slowest device.
    patience = 1

    def __init__(self, name, logs):
        self.name = name
        self.console = logs / f"{name}-console.log"
        self.console.unlink(missing_ok=True)

    def text(self, start=0):
        try:
            with open(self.console, "rb") as log:
                log.seek(start)
                text = log.read()
                # not the last line while it is still being written
                return text[: text.rfind(b"\n") + 1].decode(errors="replace")
        except FileNotFoundError:
            return ""

    def mark(self):
        return self.console.stat().st_size if self.console.exists() else 0

    def seen(self, pattern, start=0):
        return re.search(pattern, self.text(start))

    def wait(self, pattern, start=0, limit=300):
        """Waits for a line in the log, up to a limit in seconds of this computer's clock."""
        limit *= self.patience
        end = time.monotonic() + limit
        while True:
            text = self.text(start)
            if PANIC.search(text):
                raise Failed(f"{self.name}: a process panicked")
            if found := re.search(pattern, text):
                return found
            if not self.alive():
                raise Failed(f"{self.name}: the device has ended")
            if time.monotonic() > end:
                raise Failed(f"{self.name}: no line with {pattern!r} after {limit:.0f} s")
            time.sleep(0.2)

    def sleep(self, seconds):
        """Lets time pass on the device, whose clock is not this computer's."""
        end = self.clock() + seconds
        while self.clock() < end:
            time.sleep(0.1)

    def key(self, *keys):
        """Presses keys one by one; the keyboard service logs each, which is waited for."""
        for key in keys:
            start = self.mark()
            self.press(key)
            code = ECHO.get(key) or f"{key[0]:x}"
            self.wait(rf"injecting key [\s\S]*?\({code}\)", start, 60)
            self.sleep(0.3)

    def type(self, text):
        for at in range(0, len(text), self.typed_at_once):
            start, piece = self.mark(), text[at : at + self.typed_at_once].encode("ascii")
            for i in range(len(piece)):
                self.press(piece[i : i + 1])
            codes = "".join(rf"injecting key [\s\S]*?\({byte:x}\)[\s\S]*?" for byte in piece)
            self.wait(codes, start, 60)
            if "Input overflow" in self.text(start):
                raise Failed(f"{self.name}: typed too fast")
            self.sleep(0.3 if self.typed_at_once > 1 else 0)

    def enter(self, text=""):
        if text:
            self.type(text)
        self.key(ENTER)

    # From here on the steps of a person who holds the device.

    def open_sigchat(self):
        start = self.mark()
        self.key(MENU)
        self.wait("allow_mainmenu: true", start)
        self.sleep(1.5)
        self.key(DOWN, ENTER)
        self.sleep(2.5)
        start = self.mark()
        self.key(DOWN, ENTER)
        self.wait("got Chat UI Event", start)
        self.sleep(2)

    def ask_for_link(self):
        start = self.mark()
        self.key(F1)
        self.wait("ChatOp::GamChangeFocus", start)
        self.sleep(2)
        self.key(DOWN, ENTER, DOWN, DOWN)
        start = self.mark()
        self.key(ENTER)
        self.wait("modals: setting growable to", start)
        self.sleep(3)
        self.key(ENTER)
        self.wait("worker: Cmd::LinkDevice received", start)
        found = self.wait(r"sigchat/gam_app: link URL = (sgnl://\S+)|failed to link Signal Account: .*", start)
        if not found[1]:
            raise Failed(f"{self.name}: {found[0]}")
        return found[1]

    def linked(self):
        found = self.wait("sigchat/gam_app: LinkComplete|failed to link Signal Account: .*", limit=600)[0]
        if "failed" in found:
            raise Failed(f"{self.name}: {found}")
        self.key(ENTER)  # closes the QR code
        self.wait("receive loop established", limit=300)
        self.sleep(3)

    def write_to(self, account):
        self.key(F3)
        self.sleep(3)
        self.enter(account)
        self.sleep(3)

    def accept_request(self):
        self.key(ENTER)  # opens the only conversation
        self.sleep(2)
        start = self.mark()
        self.key(RIGHT)
        self.wait("cause=dpad-right|dpad-right", start)
        self.sleep(2)

    def send(self, text):
        start = self.mark()
        self.enter(text)
        found = self.wait(r"sigchat/mark: ts=\d+ peer=\S+ status=(sent|not-sent)", start, 600)
        if found[1] != "sent":
            raise Failed(f"{self.name}: the message was not sent")

    def receive(self, text, start):
        self.wait(rf"sigchat/render: thread .* dir=in .*text=\S*{re.escape(text)}", start, 600)


def together(devices, action):
    """Does the same on all devices at once."""
    errors = []

    def one(device):
        try:
            action(device)
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=one, args=(d,), daemon=True) for d in devices]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]

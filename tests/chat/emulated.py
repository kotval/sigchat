"""Precursors in the emulator Renode, on a network of their own that gateway.py serves."""
import contextlib
import os
import re
import shutil
import subprocess
import threading
import time
import xmlrpc.client
from pathlib import Path

import gateway
from device import DOWN, ENTER, UP, Device, Failed, together

HERE = Path(__file__).resolve().parent
CONTROL_PORT = 3333
FLASH_SIZE = 128 << 20


class Renode:
    def __init__(self, out, seed):
        self.log = open(out / "run/renode.log", "w")
        self.process = subprocess.Popen(
            [os.environ["RENODE"], "--disable-gui", "--plain", "--hide-log",
             "--robot-server-port", str(CONTROL_PORT)],
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
            env={**os.environ, "TMPDIR": str(out / "run")})
        self.server = xmlrpc.client.ServerProxy(f"http://127.0.0.1:{CONTROL_PORT}")
        self.lock = threading.Lock()
        for _ in range(60):
            with contextlib.suppress(OSError):
                self.server.get_keyword_names()
                break
            time.sleep(0.5)
        else:
            raise Failed("Renode does not answer, see run/renode.log")
        self.run(f"logFile @{out}/run/warnings.log")
        self.run("logLevel 2")
        self.run(f"emulation SetSeed {seed}")

    def run(self, command, *machine):
        with self.lock:
            answer = self.server.run_keyword("ExecuteCommand", [command, *machine])
        if answer["status"] != "PASS":
            raise Failed(f"Renode: {command}: {answer.get('error')}")
        return answer.get("return", "")

    def stop(self):
        self.process.terminate()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()


class RenodeDevice(Device):
    def __init__(self, renode, name, out):
        super().__init__(name, out / "run")
        self.renode = renode
        self.soc, self.ec = f"soc-{name}", f"ec-{name}"
        self.kernel = out / f"run/{name}-kernel.log"
        self.kernel.unlink(missing_ok=True)
        self.flash = out / f"run/{name}-flash.bin"
        self.prepared = prepared_flash(out, name)
        self.is_prepared = self.prepared.exists()
        if self.is_prepared:
            shutil.copyfile(self.prepared, self.flash)
        else:
            # Empty flash memory is all ones.
            with open(self.flash, "wb") as flash:
                for _ in range(FLASH_SIZE >> 20):
                    flash.write(b"\xff" * (1 << 20))
        self.create(out)

    def create(self, out):
        core = Path(os.environ["XOUS_CORE_DIR"]).resolve()
        run = self.renode.run
        run(f'emulation CreateComConnector "com-{self.name}"')
        run(f'mach create "{self.soc}"')
        run("machine LoadPlatformDescription @soc/betrusted-soc.repl")
        run("sysbus SilenceRange <0xf0003000, 0xF0003FFF>")
        run("sysbus SilenceRange <0xF0014000 100>")
        run(f"sysbus.spinor.flash BackingFile @{self.flash}")
        run(f"sysbus LoadBinary @{core}/utralib/renode/soc_csr.bin 0x20000000")
        run(f"connector Connect sysbus.com com-{self.name}")
        run(f"sysbus.uart CreateFileBackend @{self.kernel} true")
        run(f"sysbus.console CreateFileBackend @{self.console} true")
        run(f"sysbus LoadBinary @{out}/loader.bin 0x20500000")
        run(f"sysbus LoadBinary @{out}/xous.img 0x20980000")
        run("sysbus.cpu SetRegisterUnsafe 10 0x20980000")
        run("sysbus.cpu PC 0x20501000")
        # A third of the real speed. Computers do not reach the real one for two devices, and the more is
        # asked, the further the devices' clocks fall behind that of the server.
        run("sysbus.cpu PerformanceInMips 40")
        run("logLevel 3 sysbus.cpu")
        run("mach clear")
        run(f'mach create "{self.ec}"')
        run("machine LoadPlatformDescription @ec/betrusted-ec.repl")
        run(f"connector Connect sysbus.com com-{self.name}")
        run("connector Connect sysbus.wifi.wf200 switch")
        run("sysbus LoadBinary @ec/bt-ec.bin 0x20000000")
        run("sysbus LoadBinary @ec/wf200_fw.bin 0x2009C000")
        run("sysbus LoadBinary @ec/loader.bin 0x00000000")
        run("sysbus.cpu PC 0")
        run("sysbus.cpu SP 0x1001FFFC")
        run("logLevel 3 sysbus.cpu")
        run("mach clear")

    def alive(self):
        return self.renode.process.poll() is None

    def clock(self):
        found = re.search(r"TimeElapsed = (\d+):(\d+):([\d.]+)",
                          self.renode.run("machine ElapsedVirtualTime", self.soc))
        return int(found[1]) * 3600 + int(found[2]) * 60 + float(found[3])

    def press(self, key):
        for byte in key:
            self.renode.run(f"sysbus.keyboard WriteDoubleWord 0x0 {byte}", self.soc)

    def start(self):
        """Unlocks the storage and joins the network; a new device does what is needed for that first."""
        if self.is_prepared:
            self.wait(r"ROOTKEY\.BOOTPW", limit=600)
            self.sleep(3)
            self.enter("a")
            self.wait(r"PDDB\.MOUNTED", limit=600)
            self.sleep(5)
        else:
            self.format()
            self.save_network()
        self.wait(r"NET\.OK,10\.77\.0\.")
        if self.wait(r"sigchat/clock: (set from|agrees|question)")[1] == "question":
            raise Failed(f"{self.name}: the clock is wrong; run with --fresh")
        if not self.is_prepared:
            self.sleep(3)
            self.key(ENTER)  # closes the notice that the clock was set
            self.sleep(2)

    def format(self):
        """Lets a new device format its storage with the PIN "a", as sigchat-pddb-unlock.robot does."""
        self.wait(r"PDDB\.REQFMT", limit=600)
        self.sleep(3)
        self.key(UP, UP, UP, ENTER, DOWN, DOWN, ENTER)
        start = self.wait(r"ROOTKEY\.BOOTPW").end()
        self.sleep(3)
        self.enter("a")
        self.wait(r"PDDB\.CHECKPASS")
        self.sleep(3)
        self.enter()
        self.wait(r"ROOTKEY\.BOOTPW[\s\S]*ROOTKEY\.BOOTPW")
        self.sleep(3)
        self.enter("a")
        self.wait(r"PDDB\.MOUNTED", limit=1200)
        self.sleep(5)

    def save_network(self):
        # The emulated Wi-Fi chip shows this network, and takes any password.
        for command in ("wlan setssid Renode 0", "wlan setpass emulated", "wlan save"):
            self.enter(command)
            self.sleep(2)

    def stop(self):
        self.renode.stop()


def prepared_flash(out, name):
    """Where the flash memory is kept with the storage formatted, the network saved and the clock set.
    Formatting takes minutes. Another commit of xous-core may store things in another way."""
    commit = subprocess.run(["git", "-C", os.environ["XOUS_CORE_DIR"], "rev-parse", "--short=12", "HEAD"],
                            check=True, capture_output=True, text=True).stdout.strip()
    return out / f"prepared-{name}-{commit}.bin"


def load_peripherals(renode, core, out):
    """The emulated hardware, listed in the machine of the robots."""
    renode.run(f"path add @{core}/emulation")
    listed = (HERE / "../renode/sigchat-ci.resc").read_text()
    # The AES instruction of the processor reads its registers through calls that Renode has
    # since deprecated, and which cost a warning each time. Nearly all storage work runs through it.
    aes = "peripherals/vexriscv-aes.cs"
    patched = out / "run/vexriscv-aes.cs"
    patched.write_text((core / "emulation" / aes).read_text().replace("RegisterUnsafe(", "Register("))
    for line in re.findall(r"^(?:i @peripherals/\S+|EnsureTypeIsLoaded .*)$", listed, re.M):
        renode.run(line.replace(f"@{aes}", f"@{patched}"))


def start_devices(names, out, seed):
    """Two devices in one emulation, attached to one network."""
    renode = Renode(out, seed)
    try:
        load_peripherals(renode, Path(os.environ["XOUS_CORE_DIR"]).resolve(), out)
        renode.run('emulation CreateSwitch "switch"')
        renode.run(f'emulation CreateTap "{gateway.TAP}" "tap"')
        renode.run("connector Connect host.tap switch")
        devices = [RenodeDevice(renode, name, out) for name in names]
        renode.run("start")
        together(devices, RenodeDevice.start)
        if not all(d.is_prepared for d in devices):
            renode.run("pause")
            for device in devices:
                shutil.copyfile(device.flash, device.prepared)
            renode.run("start")
        return devices
    except BaseException:
        renode.stop()
        raise

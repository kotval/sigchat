#!/usr/bin/env python3
"""Links two devices to new accounts on the test server and lets them chat. Started by run.sh."""
import argparse
import asyncio
import contextlib
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import gateway
from device import Device, Failed, together

NAMES = ("alice", "bob")


class Phones:
    def __init__(self, out):
        self.lock = threading.Lock()
        self.process = subprocess.Popen([out / "test_phones"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=open(out / "run/phones.log", "w"), text=True)

    def ask(self, line):
        with self.lock:
            self.process.stdin.write(line + "\n")
            self.process.stdin.flush()
            answer = self.process.stdout.readline().strip()
        if not answer or answer.startswith("error"):
            raise Failed(f"phones: {line.split()[0]}: {answer or 'ended, see run/phones.log'}")
        return answer


@contextlib.contextmanager
def step(name, device=None):
    """Prints how long a step took, by this computer's clock and by the device's."""
    clock = device.clock if device else time.monotonic
    start, start_there = time.monotonic(), clock()
    print(f"                 {name} ...", flush=True)
    yield
    print(f"{time.monotonic() - start:5.0f} s, {clock() - start_there:4.0f} s {name}", flush=True)


def scenario(devices, phones, accounts):
    alice, bob = devices
    with step("sigchat is opened on both", alice):
        together(devices, Device.open_sigchat)

    def link(device):
        phones.ask(f"approve {device.name} {device.ask_for_link()}")
        device.linked()

    with step("their phones link both", alice):
        together(devices, link)

    with step("alice writes to bob", alice):
        start = bob.mark()
        alice.write_to(accounts["bob"])
        alice.send("hello bob")
        bob.wait("sigchat/gam_app: inbound message", start, 600)
    with step("bob accepts and sees it", alice):
        bob.sleep(8)  # the first message waits for the sender's profile
        start = bob.mark()
        bob.accept_request()
        bob.receive("hello bob", start)
    for i in range(1, 4):
        for sender, other in ((bob, alice), (alice, bob)):
            text = f"{sender.name} {i}"
            with step(f"{sender.name} sends, {other.name} receives: {text}", alice):
                start = other.mark()
                sender.send(text)
                other.receive(text, start)


def chat(start_devices, hold):
    """`start_devices` takes the names, and returns the devices once they can be used."""
    phones, devices = Phones(OUT), []
    try:
        accounts = {}
        unique = 2_000_000 + time.time_ns() // 1_000_000 % 7_000_000
        with step("two phones register"):
            for name, area in zip(NAMES, (415, 212)):
                accounts[name] = phones.ask(f"register {name} +1{area}{unique}").split()[2]
        with step("both devices start"):
            devices += start_devices(NAMES)
        scenario(devices, phones, accounts)
        print("PASS")
        if hold:
            type_along({d.name: d for d in devices})
    finally:
        for device in devices:
            device.stop()
        phones.process.kill()


def start_hosted(names, show):
    from hosted import HostedDevice
    devices = []
    try:
        for name in names:
            devices.append(HostedDevice(name, OUT, show))
        together(devices, HostedDevice.start)
        return devices
    except BaseException:
        for device in devices:
            device.stop()
        raise


def start_renode(names, seed, fresh):
    import emulated
    if fresh:
        for path in OUT.glob("prepared-*.bin"):
            path.unlink()
    print(f"                 seed {seed}")
    return emulated.start_devices(names, OUT, seed)


def type_along(devices):
    print("Both conversations are open. '<name> <text>' sends from that device, Ctrl-D ends:")
    for line in sys.stdin:
        name, _, text = line.strip().partition(" ")
        if name not in devices or not text:
            print("  alice <text>  or  bob <text>")
            continue
        other = next(d for n, d in devices.items() if n != name)
        try:
            start = other.mark()
            devices[name].send(text)
            other.receive(text, start)
            print(f"  {other.name} received it")
        except (Failed, UnicodeEncodeError) as error:
            print(f"  {error}")


def in_background(coroutine):
    """Runs the servers of the gateway in a thread, and returns when they listen."""
    loop, ready = asyncio.new_event_loop(), threading.Event()

    def serve():
        loop.run_until_complete(coroutine)
        ready.set()
        loop.run_forever()

    threading.Thread(target=serve, daemon=True).start()
    if not ready.wait(10):
        raise Failed("the gateway did not start")


def main():
    global OUT
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("relay").add_argument("directory")
    alone = commands.add_parser("hosted-device")
    alone.add_argument("directory")
    alone.add_argument("program", nargs=argparse.REMAINDER)
    for name in ("hosted", "renode"):
        test = commands.add_parser(name)
        test.add_argument("out", type=Path)
        test.add_argument("--hold", action="store_true")
        if name == "hosted":
            test.add_argument("--show", action="store_true")
        else:
            test.add_argument("--seed", type=int, default=random.randrange(1 << 31))
            test.add_argument("--fresh", action="store_true")
    args = parser.parse_args()
    if args.command == "relay":
        in_background(gateway.serve_outside(args.directory))
        threading.Event().wait()
    if args.command == "hosted-device":
        subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
        in_background(gateway.serve_ports(args.directory))
        sys.exit(subprocess.run(args.program).returncode)
    OUT = args.out
    print(f"{args.command}: logs in {OUT}/run; times are this computer's and the devices'")
    try:
        if args.command == "hosted":
            chat(lambda names: start_hosted(names, args.show), args.hold)
        else:
            # First, because the phones are in this network too
            gateway.set_up_interfaces()
            threading.Thread(target=gateway.capture, args=(OUT / "run/network.pcap",), daemon=True).start()
            in_background(gateway.serve_inside(OUT / "run"))
            chat(lambda names: start_renode(names, args.seed, args.fresh), args.hold)
    except Failed as error:
        sys.exit(f"FAIL {error}")


if __name__ == "__main__":
    main()

"""The network of the emulated devices, inside a network namespace of its own.

Gives out addresses (DHCP), answers the names of the test server and of the time server (DNS),
tells the time (NTP), and passes the ports of the test server on through Unix sockets, which
work across network namespaces. No packet leaves this computer.
"""
import asyncio
import socket
import struct
import subprocess
import time

TAP = "sigchat0"
ADDRESS = "10.77.0.1"
SERVER_NAME = "signal.test"
NAMES = {SERVER_NAME, "time.google.com"}
PORTS = (18443, 18444, 18445, 18446)
NTP_UNIX_OFFSET = 2_208_988_800
# Frames of more than about 1500 bytes, header included, get lost in the emulated Wi-Fi.
MTU = 1400


def set_up_interfaces():
    for command in (
        "ip link set lo up",
        f"ip tuntap add {TAP} mode tap",
        f"ip addr add {ADDRESS}/24 dev {TAP}",
        f"ip link set {TAP} mtu {MTU} up",
    ):
        subprocess.run(command.split(), check=True)


def capture(path):
    """Records what the devices send and receive, for Wireshark. Never returns."""
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
    sock.bind((TAP, 0))
    with open(path, "wb", buffering=0) as log:
        log.write(struct.pack("=IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))
        while True:
            frame, now = sock.recv(65535), time.time()
            log.write(struct.pack("=IIII", int(now), int(now % 1 * 1e6), len(frame), len(frame)) + frame)


class Dhcp(asyncio.DatagramProtocol):
    def __init__(self):
        self.leases = {}

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, _):
        if len(data) < 241 or data[0] != 1 or data[236:240] != b"\x63\x82\x53\x63":
            return
        options, at = {}, 240
        while at + 1 < len(data) and data[at] != 255:
            if data[at] == 0:
                at += 1
                continue
            options[data[at]] = data[at + 2 : at + 2 + data[at + 1]]
            at += 2 + data[at + 1]
        answer = {b"\x01": 2, b"\x03": 5}.get(options.get(53))
        if answer is None:
            return
        mac = data[28:34]
        if mac not in self.leases:
            address = f"10.77.0.{10 + len(self.leases)}"
            self.leases[mac] = socket.inet_aton(address)
            # The emulated devices do not answer ARP requests, so they would be lost after a minute.
            subprocess.run(["ip", "neigh", "replace", address, "lladdr", mac.hex(":"),
                            "nud", "permanent", "dev", TAP], check=True)
        lease = self.leases[mac]
        gateway = socket.inet_aton(ADDRESS)
        reply = struct.pack("!4B4sHH4s4s4s4s16s192x", 2, 1, 6, 0, data[4:8], 0, 0x8000,
                            bytes(4), lease, gateway, bytes(4), data[28:44])
        reply += b"\x63\x82\x53\x63" + bytes((53, 1, answer, 54, 4)) + gateway
        reply += bytes((51, 4)) + struct.pack("!I", 86400) + bytes((1, 4, 255, 255, 255, 0))
        reply += bytes((3, 4)) + gateway + bytes((6, 4)) + gateway + b"\xff"
        self.transport.sendto(reply.ljust(300, b"\0"), ("255.255.255.255", 68))


class Dns(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, peer):
        try:
            labels, at = [], 12
            while data[at]:
                labels.append(data[at + 1 : at + 1 + data[at]].decode().lower())
                at += 1 + data[at]
            kind = struct.unpack("!H", data[at + 1 : at + 3])[0]
        except (IndexError, UnicodeDecodeError, struct.error):
            return
        known = ".".join(labels) in NAMES
        found = known and kind == 1
        reply = data[:2] + struct.pack("!5H", 0x8180 if known else 0x8183, 1, int(found), 0, 0)
        reply += data[12 : at + 5]
        if found:
            reply += struct.pack("!HHHIH", 0xC00C, 1, 1, 60, 4) + socket.inet_aton(ADDRESS)
        self.transport.sendto(reply, peer)


class Ntp(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, peer):
        if len(data) < 48:
            return
        now = time.time() + NTP_UNIX_OFFSET
        stamp = struct.pack("!II", int(now), int(now % 1 * 2**32))
        reply = struct.pack("!BBBb", 0x24, 1, 0, -20) + bytes(8) + b"TEST" + stamp + data[40:48] + stamp + stamp
        self.transport.sendto(reply, peer)


async def _pump(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()


async def _join(reader, writer, connect):
    try:
        other_reader, other_writer = await connect()
    except OSError:
        writer.close()
        return
    await asyncio.gather(_pump(reader, other_writer), _pump(other_reader, writer))


async def serve_outside(directory):
    """On the side of the test server: from the Unix sockets to its ports."""
    for port in PORTS:
        await asyncio.start_unix_server(
            lambda r, w, port=port: _join(r, w, lambda: asyncio.open_connection("127.0.0.1", port)),
            f"{directory}/{port}.sock")


async def serve_ports(directory):
    """On the side of the devices: from the ports to the Unix sockets."""
    for port in PORTS:
        path = f"{directory}/{port}.sock"
        await asyncio.start_server(
            lambda r, w, path=path: _join(r, w, lambda: asyncio.open_unix_connection(path)), "0.0.0.0", port)


async def serve_inside(directory):
    """All that the emulated devices need."""
    await serve_ports(directory)
    loop = asyncio.get_running_loop()
    for protocol, port in ((Dhcp, 67), (Dns, 53), (Ntp, 123)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, TAP.encode())
        sock.setblocking(False)
        sock.bind(("0.0.0.0", port))
        await loop.create_datagram_endpoint(protocol, sock=sock)

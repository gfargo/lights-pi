"""Finding DMX interfaces: USB adapters and Art-Net nodes.

USB: FTDI chips by USB id (the ENTTEC DMX USB Pro and most others are FTDI),
from pyserial's ``list_ports`` and, on Linux, sysfs. QLC+ takes an FTDI
adapter away from the kernel's serial driver while it has it open, so a
patched interface has no serial port there but is still in sysfs.

Art-Net: an ArtPoll broadcast, and the replies parsed.

This only looks; what QLC+ can drive is its own list (output_patch.py). The
sockets are the standard library's, so under eventlet a scan yields to the
rest of the server: import this module after monkey-patching.
"""
import ipaddress
import select
import socket
import struct
import time
from pathlib import Path

FTDI_VID = 0x0403
FTDI_PIDS = (0x6001, 0x6010, 0x6011, 0x6014, 0x6015)

ARTNET_PORT = 6454
ARTNET_ID = b"Art-Net\x00"
OP_POLL = 0x2000
OP_POLL_REPLY = 0x2100
PROTOCOL_VERSION = 14


# ── USB ──

def describe_usb(vid, pid, serial=None, product=None, manufacturer=None, device=None) -> dict | None:
    """One interface, or None if the USB id isn't a DMX adapter's."""
    if vid != FTDI_VID or pid not in FTDI_PIDS:
        return None
    words = f"{manufacturer or ''} {product or ''}".lower()
    if "enttec" in words or "dmx usb pro" in words:
        kind, label = "enttec_pro", "ENTTEC DMX USB Pro"
    else:
        # The Open DMX USB and plain serial cables use the same chip.
        kind, label = "ftdi", "USB DMX interface (FTDI)"
    return {"kind": kind, "label": label, "vid": f"{vid:04x}", "pid": f"{pid:04x}",
            "serial": serial or "", "product": product or "", "manufacturer": manufacturer or "",
            "device": device}


def serial_ports() -> list | None:
    """pyserial's port list; None when pyserial isn't installed."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return None
    return list(list_ports.comports())


def sysfs_usb(root: str) -> list:
    """The DMX adapters under /sys/bus/usb/devices."""
    found = []
    for entry in sorted(Path(root).glob("*")) if root else []:
        def read(name, entry=entry):
            try:
                return (entry / name).read_text().strip()
            except (OSError, UnicodeDecodeError):
                return None
        try:
            vid, pid = int(read("idVendor") or "", 16), int(read("idProduct") or "", 16)
        except ValueError:
            continue
        item = describe_usb(vid, pid, read("serial"), read("product"), read("manufacturer"))
        if item:
            found.append(item)
    return found


def usb_interfaces(ports: list, from_sysfs: list = ()) -> list:
    """Serial ports (``list_ports`` objects) and sysfs entries, one per device."""
    found = {}
    described = [describe_usb(p.vid, p.pid, p.serial_number, p.product, p.manufacturer, p.device)
                 for p in ports]
    for item in [*described, *from_sysfs]:
        if item:
            # A chip with several ports lists once.
            found.setdefault((item["vid"], item["pid"], item["serial"] or item["device"]), item)
    return list(found.values())


# ── Art-Net ──

def build_artpoll() -> bytes:
    # ID, OpCode (little-endian), protocol version, flags, diagnostics priority.
    return ARTNET_ID + struct.pack("<H", OP_POLL) + struct.pack(">H", PROTOCOL_VERSION) + b"\x00\x00"


def _text(field: bytes) -> str:
    return field.split(b"\x00", 1)[0].decode("latin-1").strip()


def parse_artpoll_reply(data: bytes, source: str = "") -> dict | None:
    """One node from an ArtPollReply; None for anything else. *source* is the
    sender's address, used when the reply carries none."""
    if len(data) < 108 or data[:8] != ARTNET_ID or struct.unpack_from("<H", data, 8)[0] != OP_POLL_REPLY:
        return None
    carried = str(ipaddress.IPv4Address(data[10:14]))
    universes = []
    if len(data) >= 194:
        net, subnet = data[18] & 0x7F, data[19] & 0x0F
        ports = min(struct.unpack_from(">H", data, 172)[0], 4)
        for index in range(ports):
            if data[174 + index] & 0x80:             # the port can output Art-Net data
                universes.append(net << 8 | subnet << 4 | data[190 + index] & 0x0F)
    return {
        "ip": source or carried,
        "short_name": _text(data[26:44]),
        "long_name": _text(data[44:108]),
        "mac": ":".join(f"{b:02x}" for b in data[201:207]) if len(data) >= 207 else "",
        "bind_index": data[211] if len(data) >= 212 else 0,
        "universes": universes,
    }


def _usable(address: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return not (ip.is_loopback or ip.is_unspecified or ip.is_multicast)


def default_ipv4() -> str | None:
    """The address of the interface the default route uses."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 1))     # sends nothing
            return probe.getsockname()[0]
        except OSError:
            return None


def poll_targets(local_ips: list) -> list:
    """[(send from, send to)]: on each interface the limited broadcast and,
    assuming a /24, the directed one."""
    targets = []
    for ip in dict.fromkeys(local_ips):
        targets += [(ip, "255.255.255.255"), (ip, f"{ip.rsplit('.', 1)[0]}.255")]
    return targets or [("", "255.255.255.255")]


def _udp_socket(address: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        # QLC+ holds the Art-Net port while it outputs; share it.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind((address, port))
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    return sock


def scan_artnet(local_ips: list, timeout: float = 1.5, targets: list | None = None,
                port: int = ARTNET_PORT) -> list:
    """Art-Net nodes that answer a poll within *timeout* seconds, sorted by
    address. This machine's own answers (QLC+ is a node too) are left out.
    Raises OSError if no poll could be sent."""
    local = [ip for ip in local_ips if _usable(ip)]
    sockets = {}
    nodes = {}
    try:
        # Nodes answer to the Art-Net port; some answer the sender instead.
        try:
            sockets[""] = _udp_socket("", port)
        except OSError:
            sockets[""] = _udp_socket("", 0)
        sent, error = 0, None
        for source, destination in targets if targets is not None else poll_targets(local):
            try:
                if source not in sockets:
                    sockets[source] = _udp_socket(source, 0)
                sockets[source].sendto(build_artpoll(), (destination, port))
                sent += 1
            except OSError as e:
                error = e
        if not sent:
            raise error or OSError("nothing to poll")
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            ready, _, _ = select.select(list(sockets.values()), [], [], left)
            for sock in ready:
                try:
                    data, (address, _) = sock.recvfrom(1024)
                except OSError:
                    continue
                node = parse_artpoll_reply(data, address)
                if node and node["ip"] not in local:
                    nodes[(node["ip"], node["bind_index"])] = node
    finally:
        for sock in sockets.values():
            sock.close()
    return [nodes[key] for key in sorted(nodes, key=lambda k: (ipaddress.ip_address(k[0]), k[1]))]

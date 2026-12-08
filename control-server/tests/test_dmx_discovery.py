"""USB DMX interfaces and the Art-Net poll (dmx_discovery.py)."""
import socket
import struct
import threading
from types import SimpleNamespace

import dmx_discovery as d


def port(vid=0x0403, pid=0x6001, serial="EN000001", product="DMX USB PRO", manufacturer="ENTTEC",
         device="/dev/cu.usbserial-EN000001"):
    return SimpleNamespace(vid=vid, pid=pid, serial_number=serial, product=product,
                           manufacturer=manufacturer, device=device)


# ── USB ──

def test_an_enttec_pro_and_a_plain_ftdi():
    pro, cable = d.usb_interfaces([port(), port(serial="A1", product="FT232R USB UART", manufacturer="FTDI")])
    assert (pro["kind"], pro["label"], pro["vid"], pro["pid"], pro["serial"]) == (
        "enttec_pro", "ENTTEC DMX USB Pro", "0403", "6001", "EN000001")
    assert (cable["kind"], cable["label"]) == ("ftdi", "USB DMX interface (FTDI)")


def test_other_devices_are_left_out():
    assert d.usb_interfaces([port(vid=0x05AC), port(pid=0x1234), port(vid=None, pid=None)]) == []


def test_a_claimed_interface_is_found_in_sysfs(tmp_path):
    def device(name, **files):
        (tmp_path / name).mkdir()
        for key, value in files.items():
            (tmp_path / name / key).write_text(value + "\n")

    device("1-1.3", idVendor="0403", idProduct="6001", serial="EN000001", product="DMX USB PRO",
           manufacturer="ENTTEC")
    device("1-1.1", idVendor="0424", idProduct="ec00")
    device("1-1:1.0")
    found = d.sysfs_usb(str(tmp_path))
    assert [(f["kind"], f["serial"], f["device"]) for f in found] == [("enttec_pro", "EN000001", None)]
    # One entry when the serial port is there too.
    assert [f["device"] for f in d.usb_interfaces([port()], found)] == ["/dev/cu.usbserial-EN000001"]
    assert d.sysfs_usb("") == []


# ── Art-Net ──

def reply(ip="192.0.2.50", short=b"Node", long=b"Test node", net=0, subnet=1, ports=((0x80, 2), (0x40, 3)),
          bind=1, length=239) -> bytes:
    data = bytearray(239)
    data[:8] = b"Art-Net\x00"
    struct.pack_into("<H", data, 8, 0x2100)
    data[10:14] = socket.inet_aton(ip)
    data[18], data[19] = net, subnet
    data[26:26 + len(short)] = short
    data[44:44 + len(long)] = long
    struct.pack_into(">H", data, 172, len(ports))
    for index, (kind, universe) in enumerate(ports):
        data[174 + index], data[190 + index] = kind, universe
    data[201:207] = bytes.fromhex("020000000001")
    data[211] = bind
    return bytes(data[:length])


def test_artpoll_packet():
    assert d.build_artpoll() == b"Art-Net\x00\x00\x20\x00\x0e\x00\x00"


def test_parses_a_reply():
    assert d.parse_artpoll_reply(reply()) == {
        "ip": "192.0.2.50", "short_name": "Node", "long_name": "Test node", "mac": "02:00:00:00:00:01",
        "bind_index": 1, "universes": [18],            # sub-net 1, universe 2; the input port is left out
    }
    assert d.parse_artpoll_reply(reply(net=1), "192.0.2.51")["ip"] == "192.0.2.51"
    assert d.parse_artpoll_reply(reply(net=1))["universes"] == [274]


def test_a_short_reply_still_names_the_node():
    node = d.parse_artpoll_reply(reply(length=108))
    assert node["short_name"] == "Node" and node["universes"] == [] and node["mac"] == ""


def test_anything_else_is_ignored():
    for data in (b"", b"hello" * 40, d.build_artpoll(), reply(length=107), b"Art-Net\x00\x00\x50" + bytes(200)):
        assert d.parse_artpoll_reply(data) is None


def test_poll_targets():
    assert d.poll_targets(["192.0.2.11", "192.0.2.11"]) == [
        ("192.0.2.11", "255.255.255.255"), ("192.0.2.11", "192.0.2.255")]
    assert d.poll_targets([]) == [("", "255.255.255.255")]


def test_scan_collects_replies_over_udp():
    """Against a node on loopback that answers the sender."""
    node = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    node.bind(("127.0.0.1", 0))
    node.settimeout(5)
    port_number = node.getsockname()[1]

    def answer():
        data, sender = node.recvfrom(100)
        assert data == d.build_artpoll()
        for packet in (b"noise", reply(), reply(), reply(bind=2)):
            node.sendto(packet, sender)

    thread = threading.Thread(target=answer)
    thread.start()
    try:
        found = d.scan_artnet([], timeout=0.5, targets=[("127.0.0.1", "127.0.0.1")], port=port_number)
    finally:
        thread.join(5)
        node.close()
    assert [(n["ip"], n["bind_index"]) for n in found] == [("127.0.0.1", 1), ("127.0.0.1", 2)]

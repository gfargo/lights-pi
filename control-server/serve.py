#!/usr/bin/env python3
"""Run the control server on a desktop computer, or from another program.

    LIGHTS_HOST=desktop python serve.py [--host 127.0.0.1] [--port 0]

Prints ``READY port=<n>`` on stdout once it is listening, so a launcher can
let the server pick a free port. It listens on this computer only unless told
otherwise, and listening for other devices needs ``LIGHTS_PASSWORD``.
SIGTERM, SIGINT and SIGHUP stop it, and the QLC+ it runs (LIGHTS_HOST=desktop).

A Raspberry Pi install doesn't use this: it runs gunicorn (gunicorn.conf.py).
"""
# app.py may only be imported after eventlet has patched the standard library,
# so nothing here imports it (or Flask) at the top.
import argparse
import ipaddress
import os
import signal
import socket
import sys


def is_loopback(host: str) -> bool:
    host = host.strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def bind_error(host: str, password: str | None) -> str | None:
    """Why the server must not listen on *host*; None if it may."""
    if is_loopback(host) or (password or "").strip():
        return None
    return (f"refusing to listen on {host!r}: anyone on the network could control the lights. "
            "Set LIGHTS_PASSWORD, or use --host 127.0.0.1")


def lan_addresses() -> list:
    """Names other devices on the network may reach this computer by."""
    name = socket.gethostname().lower()
    found = [name, f"{name.split('.')[0]}.local"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 1))     # picks the outgoing interface; sends nothing
            found.append(probe.getsockname()[0])
        except OSError:
            pass
    return list(dict.fromkeys(found))


def ui_origins(host: str, port: int, others=lan_addresses) -> list:
    """The origins a browser may load the UI from, for CORS and Socket.IO."""
    names = ["127.0.0.1", "localhost"]
    if host == "::1":
        names.append("[::1]")
    if not is_loopback(host):
        bare = host.strip("[]")
        if bare not in ("0.0.0.0", "::"):
            names.append(f"[{bare}]" if ":" in bare else bare)
        names += others()
    return [f"http://{name}:{port}" for name in dict.fromkeys(names)]


def address_of(host: str, port: int) -> tuple:
    """(family, socket address) to listen on, preferring IPv4 for names."""
    found = socket.getaddrinfo(host.strip("[]"), port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
    family, *_, address = min(found, key=lambda info: info[0] != socket.AF_INET)
    return family, address


def parse_args(argv=None, env=os.environ) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the lighting control server.")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (default: %(default)s)")
    parser.add_argument("--port", type=int, default=int(env.get("CONTROL_PORT") or 0),
                        help="port to listen on; 0 picks a free one (default: CONTROL_PORT, else 0)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    problem = bind_error(args.host, os.getenv("LIGHTS_PASSWORD"))
    if problem:
        print(problem, file=sys.stderr)
        return 2

    import eventlet
    eventlet.monkey_patch()
    import eventlet.wsgi

    family, address = address_of(args.host, args.port)
    listener = eventlet.listen(address, family=family, reuse_port=False)
    port = listener.getsockname()[1]
    # Read by app.py as it is imported.
    os.environ["CONTROL_PORT"] = str(port)
    origins = [os.getenv("LIGHTS_ALLOWED_ORIGINS", ""), *ui_origins(args.host, port)]
    os.environ["LIGHTS_ALLOWED_ORIGINS"] = ",".join(filter(None, origins))

    import app as server

    def shut_down(signum, frame):
        server.HOST.stop()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)     # background threads and open event streams don't hold us up

    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is not None and signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, shut_down)

    server.init_runtime()
    print(f"READY port={port}", flush=True)
    try:
        eventlet.wsgi.server(listener, server.app, log_output=False)
    finally:
        server.HOST.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""A stand-in for the ``qlcplus`` executable, for the desktop host's tests.

``install(folder)`` writes it there as ``qlcplus``. Run, it serves its web port
with QLC+'s ``--web-auth-file`` login and ``/loadProject`` upload format, notes
its arguments in ``argv.json``, its ``HOME`` in ``home.txt`` and what was
uploaded in ``loaded.qxw``.
Files in its folder change what it does:

- ``exit``     exit at once with status 3
- ``stubborn`` ignore SIGTERM
- ``refuse``   answer /loadProject with a 500
- ``drop``     stop listening after a /loadProject but keep running, as
               QLC+ once did after two loads close together
- ``taken``    keep running with no web server when the port is taken, as
               QLC+ does (otherwise it exits)
"""
import sys
from pathlib import Path

_PROGRAM = r'''
import base64, hashlib, json, os, signal, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

here = Path(__file__).resolve().parent
args = sys.argv[1:]

def option(name):
    return args[args.index(name) + 1] if name in args else None

(here / "argv.json").write_text(json.dumps(args))
(here / "home.txt").write_text(os.environ.get("HOME", ""))
print("fake qlcplus starting", flush=True)
if (here / "exit").exists():
    sys.exit(3)
if (here / "stubborn").exists():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

def authorized(header):
    if not (header or "").startswith("Basic "):
        return False
    user, _, password = base64.b64decode(header[6:]).decode().partition(":")
    for line in Path(option("--web-auth-file")).read_text().splitlines():
        name, digest, level, kind, salt = line.split(":")
        if name == user and level == "100" and kind == "sha1":
            return hashlib.sha1((password + salt).encode()).hexdigest() == digest
    return False

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if not authorized(self.headers.get("Authorization")):
            return self.reply(401)
        if self.path != "/loadProject" or (here / "refuse").exists():
            return self.reply(500)
        # As QLC+ 4.14 cuts the project out of the multipart body.
        xml = body[body.index(b"\n\r\n") + 3:]
        xml = xml[:xml.rindex(b"\n\r\n") + 1]
        (here / "loaded.qxw").write_bytes(xml)
        if (here / "drop").exists():
            server.shutdown()        # this handler runs on its own thread
            server.server_close()
        self.reply(200)

import time
try:
    server = ThreadingHTTPServer(("127.0.0.1", int(option("--web-port"))), Handler)
except OSError:
    if not (here / "taken").exists():
        raise
    while True:
        time.sleep(1)
server.serve_forever()
while True:      # "drop": no web server, still running
    time.sleep(1)
'''


def install(folder: Path) -> Path:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    binary = folder / "qlcplus"
    binary.write_text(f"#!{sys.executable}\n{_PROGRAM}")
    binary.chmod(0o755)
    return binary

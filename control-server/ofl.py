"""The Open Fixture Library (https://open-fixture-library.org): search it and
fetch a fixture's QLC+ export, for the fixture editor's import.

The server only talks to OFL when the user searches or imports, with short
timeouts and a generic User-Agent. Requests go through ``requests``, which
under the eventlet worker is green I/O, the same as the AI provider calls in
app.py; nothing here blocks the hub. Parsing and URL building are pure so
they can be tested on recorded replies.

Endpoints (checked against OFL's REST docs, docs/rest-api.md in
OpenLightingProject/open-fixture-library, and the live site, Dec 2026):

- ``POST /api/v1/get-search-results`` with ``{"searchQuery", "manufacturersQuery": [],
  "categoriesQuery": []}`` answers ``[{"key": "<manufacturer>/<fixture>", "name", "color"}]``.
- ``GET /<manufacturer>/<fixture>.qlcplus_4.12.2`` is the fixture's QLC+
  export (``application/x-qlc-fixture``), the file behind the site's own
  "QLC+ 4.12.2" download link; 4.12.2 is the current QLC+ export plugin.
"""
import json
import re
import time

BASE_URL = "https://open-fixture-library.org"
SEARCH_URL = f"{BASE_URL}/api/v1/get-search-results"
QLC_EXPORT_PLUGIN = "qlcplus_4.12.2"
USER_AGENT = "lights-pi"
TIMEOUT = (5, 10)            # (connect, read) seconds
TOTAL_S = 30                 # the whole reply, however slowly it trickles in
MAX_RESULTS = 50
MAX_QUERY = 100
MAX_SEARCH_BYTES = 2 * 1024 * 1024
MAX_EXPORT_BYTES = 1024 * 1024

# Manufacturer and fixture keys are lower-case letters, digits and hyphens
# (OFL's schemas/manufacturers.json and fixture file names).
_KEY = re.compile(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*")


class OflError(Exception):
    """A failed search or download, with the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def valid_key(key) -> bool:
    return isinstance(key, str) and len(key) <= 200 and _KEY.fullmatch(key) is not None


def search_body(query: str) -> dict:
    """The JSON body of a search for *query*; raises OflError for an empty one."""
    query = " ".join(str(query or "").split())[:MAX_QUERY]
    if len(query) < 2:
        raise OflError("Type at least two letters to search", 400)
    return {"searchQuery": query, "manufacturersQuery": [], "categoriesQuery": []}


def page_url(key: str) -> str:
    return f"{BASE_URL}/{key}"


def export_url(key: str) -> str:
    """Where a fixture's QLC+ .qxf export is; raises OflError for a bad key."""
    if not valid_key(key):
        raise OflError("That isn't an Open Fixture Library fixture", 400)
    return f"{BASE_URL}/{key}.{QLC_EXPORT_PLUGIN}"


def parse_search(data, limit: int = MAX_RESULTS) -> list:
    """The fixtures in a search reply: [{"key", "name", "manufacturer_key", "url"}].
    Entries that don't look right are skipped; a reply that isn't a list is an error."""
    if not isinstance(data, list):
        raise OflError("The Open Fixture Library sent a search reply this server doesn't understand")
    found = []
    for item in data:
        if not isinstance(item, dict) or not valid_key(item.get("key")):
            continue
        key = item["key"]
        name = item.get("name")
        name = " ".join(name.split()) if isinstance(name, str) and name.strip() else key
        found.append({"key": key, "name": name, "manufacturer_key": key.split("/")[0], "url": page_url(key)})
        if len(found) >= limit:
            break
    return found


def failure_message(exc: Exception) -> OflError:
    """A clear message for a request that didn't get an answer."""
    import requests

    if isinstance(exc, requests.Timeout):
        return OflError("The Open Fixture Library didn't answer in time. Try again, or check this "
                        "server's internet connection.", 504)
    if isinstance(exc, requests.ConnectionError):
        return OflError("Couldn't reach the Open Fixture Library (open-fixture-library.org). This server "
                        "needs an internet connection to search it; you can still import a .qxf file "
                        "you downloaded yourself.", 502)
    return OflError(f"The request to the Open Fixture Library failed: {exc}", 502)


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

class _TooSlow(Exception):
    """The whole reply took longer than TOTAL_S."""


def _eventlet_timeout():
    """An eventlet.Timeout for the whole read when the worker is green, else
    None. A green socket can sit in recv() with no chunk arriving for the
    clock check below to run in, so the deadline has to interrupt it."""
    try:
        from eventlet import Timeout
        from eventlet.patcher import is_monkey_patched
    except ImportError:
        return None
    return Timeout(TOTAL_S, _TooSlow) if is_monkey_patched("socket") else None


def _read(resp, limit: int, clock=time.monotonic) -> bytes:
    import requests

    declared = (getattr(resp, "headers", None) or {}).get("Content-Length", "")
    if str(declared).isdigit() and int(declared) > limit:
        raise OflError("The Open Fixture Library sent more than expected", 502)
    deadline = clock() + TOTAL_S
    data = b""
    timeout = _eventlet_timeout()
    try:
        for chunk in resp.iter_content(64 * 1024):
            data += chunk
            if len(data) > limit:
                raise OflError("The Open Fixture Library sent more than expected", 502)
            if clock() > deadline:
                raise OflError("The Open Fixture Library didn't finish its answer in time. Try again.", 504)
    except _TooSlow:
        raise OflError("The Open Fixture Library didn't finish its answer in time. Try again.", 504) from None
    except requests.RequestException as e:
        # A read timeout part-way through comes back as a ConnectionError.
        raise OflError("The Open Fixture Library stopped answering part-way through. Try again.", 504) from e
    finally:
        if timeout is not None:
            timeout.cancel()
    return data


def _send(method: str, url: str, limit: int, **kwargs) -> tuple:
    """(status, body bytes) of one request; raises OflError."""
    import requests

    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    try:
        # No redirects: OFL serves renamed fixtures in place, so a 3xx is a
        # failure rather than a hop to somewhere else.
        resp = requests.request(method, url, headers=headers, timeout=TIMEOUT, stream=True,
                                allow_redirects=False, **kwargs)
        with resp:
            return resp.status_code, _read(resp, limit)
    except requests.RequestException as e:
        raise failure_message(e) from None


def search(query: str, send=None) -> list:
    """Search OFL. *send* stands in for the HTTP request in tests."""
    body = search_body(query)
    status, data = (send or _send)("POST", SEARCH_URL, MAX_SEARCH_BYTES, json=body,
                                   headers={"Accept": "application/json"})
    if status != 200:
        raise OflError(f"The Open Fixture Library's search failed (HTTP {status})", 502)
    try:
        reply = json.loads(data)
    except ValueError:
        raise OflError("The Open Fixture Library sent a search reply this server doesn't understand") from None
    return parse_search(reply)


def download(key: str, send=None) -> bytes:
    """A fixture's QLC+ export. *send* stands in for the HTTP request in tests."""
    url = export_url(key)
    status, data = (send or _send)("GET", url, MAX_EXPORT_BYTES)
    if status == 404:
        raise OflError(f"The Open Fixture Library has no fixture {key}", 404)
    if status != 200:
        raise OflError(f"Downloading {key} from the Open Fixture Library failed (HTTP {status})", 502)
    return data

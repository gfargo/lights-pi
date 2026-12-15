"""Take secrets out of text before it leaves the machine (the support bundle).

Two ways in, used together:

- **By value.** :func:`secret_values` collects what the server knows to be
  secret (every setting whose name says so, and passwords inside URLs), and
  those are struck whatever the line around them says. A short or numeric one
  only as a whole word or number, or "1000" would take the middle out of
  "21000". In a show's own files, which have to stay loadable, one that could
  be ordinary show data is left alone (:meth:`Redactor.show`).
- **By shape.** For secrets the server doesn't know: passwords, tokens, keys,
  PINs, authorization headers, cookies, URL query values and credentials,
  private keys, well-known key formats and, in logs, any long random-looking
  word. It errs towards striking too much.

Log lines the server wrote itself are JSON, and for those only the fields in
``LOG_KEYS`` are kept: a field nobody has looked at is left out by name.

Network names and addresses are kept: they are what a network fault is made of.

Pure: no files, no environment; the caller passes both in.
"""
import json
import re
from collections.abc import Iterable, Mapping
from urllib.parse import quote, quote_plus, unquote
from xml.sax.saxutils import escape

MARK = "[redacted]"
MIN_VALUE_LEN = 4       # a shorter "secret" would be struck out of ordinary words
MAX_LINE = 16 * 1024    # a longer line is cut before the patterns run over it (a Pi 3 does the running)
SHORT_VALUE_LEN = 12    # a shorter secret is only struck as a whole word
SHOW_VALUE_LEN = 8      # a shorter one can't be told from show data
MAX_WORD_LEN = 24       # letters only, up to this, is a word

# A setting with one of these in its name holds a secret.
SECRET_NAME = re.compile(
    r"key|token|secret|passw|passphrase|passcode|psk|auth|cred|cookie|webhook|dsn|private|licen[cs]e"
    r"|(?<![a-z])(?:pin|pass|pwd|pw|sig)(?![a-z])", re.IGNORECASE)
_TRIVIAL_VALUES = frozenset({"true", "false", "none", "null", "auto", "open"})

# Fields of the server's own JSON log lines that may be shown. Anything else
# is replaced by its name under "omitted".
LOG_KEYS = frozenset({
    "action", "address", "applied", "audio_file", "buckets", "bytes", "channel", "chase",
    "consecutive_timeouts", "cue_list", "cue_list_count", "cue_list_id", "cue_lists", "device",
    "effect", "elapsed_ms", "error", "event", "event_type", "exception", "fixture_id", "format",
    "group", "hint", "host", "index", "lane", "level", "line", "logger", "look", "mapping", "model",
    "moved_to", "origin", "part", "path", "plugin", "port", "proposed", "provider", "purpose",
    "queued", "reason", "ref", "restarts", "retry_in_s", "rounds", "scene", "seconds", "stack",
    "tap_chases", "timestamp", "universe", "usage", "value", "what",
})

_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.DOTALL)

_RULES: tuple = tuple((re.compile(pattern, re.IGNORECASE), repl) for pattern, repl in (
    # user:password@ in a URL
    (r"\b([a-z][a-z0-9+.-]{0,30}://)[^/\s\"'<>]+@", rf"\1{MARK}@"),
    # webhook URLs are secrets in their path
    (r"(hooks\.slack\.com/services|discord(?:app)?\.com/api/webhooks)/[^\s\"'<>]+", rf"\1/{MARK}"),
    # whole headers
    (r"\b(authorization|proxy-authorization|set-cookie|cookie|x-api-key|x-auth(?:-[a-z]{1,20}){0,3})"
     r"([\"']?\s*[:=]\s*)(?=\S).*", rf"\1\2{MARK}"),
    (r"\b(bearer|basic)(\s+)[a-z0-9._~+/=-]{8,}", rf"\1\2{MARK}"),
    # every query value
    (r"([?&][\w.%\[\]-]+=)[^&\s\"'<>]+", rf"\1{MARK}"),
    # a password and whatever follows it on the line: a passphrase may have spaces
    (r"((?:password|passwd|passphrase|passcode|psk|(?<![a-z])(?:pwd|pw|pin))s?(?![a-z])[\"']?)"
     r"(\s*[:=]\s*|\s+)(?=\S).*",
     rf"\1\2{MARK}"),
    # name = value, for other secrets
    (r"((?:token|secret|api[_ -]?key|access[_ -]?key|private[_ -]?key|licen[cs]e[_ -]?key|credential|(?<![a-z])key)"
     r"(?![a-z])[\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+)", rf"\1{MARK}"),
    # a session id: only after "=", or quoted ("session: opened" is an ordinary line)
    (r"((?<![a-z])session(?:[_ -]?(?:id|key))?(?:\s*=\s*|[\"']\s*:\s*(?=[\"'])))(\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+)",
     rf"\1{MARK}"),
    # "token abc123...": no separator, so only a word that has a digit in it
    (r"((?:token|secret|api[_ -]?key|licen[cs]e(?:[_ -]?key)?)\s+)(?=[\w.-]*\d)[\w.-]{6,}", rf"\1{MARK}"),
))

_KEY_FORMATS = re.compile(
    r"\bsk-[A-Za-z0-9_\-*]{4,}|\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]+|\bwhsec_[A-Za-z0-9]+"
    r"|\bre_[A-Za-z0-9]{8,}_[A-Za-z0-9]+|\bgh[pousr]_[A-Za-z0-9]{10,}|\bgithub_pat_\w{10,}"
    r"|\bxox[abprs]-[\w-]{6,}|\bAKIA[0-9A-Z]{16}\b|\bAIza[\w-]{20,}|\btskey-[\w-]{6,}"
    r"|\beyJ[\w-]{4,}\.[\w-]{4,}\.[\w-]*")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,24}\b")
_UNIT_SUFFIXES = (".service", ".socket", ".slice", ".timer", ".target", ".mount", ".scope")
# 32 or more characters of a key's alphabet with both letters and digits. "/" is
# left out so that a file path isn't one long word.
_LONG_TOKEN = re.compile(r"(?<![\w+=-])(?=[\w+=-]*\d)(?=[\w+=-]*[A-Za-z])[\w+=-]{32,}")
_SECRET_FIELD = re.compile(r"passw|passphrase|passcode|psk|secret|api_?key|(?<![a-z])(?:token|pin|pw)(?![a-z])",
                           re.IGNORECASE)
_NUMBER = re.compile(r"[+-]?\d[\d .,:_-]*")
# Where a word or number may begin and end. An escape written just before it
# (\n in a JSON file, %3D in a URL) is not part of the word.
_STARTS = r"(?:(?<![^\W_])|(?<=\\[ntr])|(?<=%[0-9A-Fa-f]{2}))"
_ENDS = r"(?![^\W_])"


def parse_env_text(text: str) -> dict:
    """NAME=value lines of a .env file, quotes and ``export`` removed. A value
    with a trailing ``# comment`` keeps it: secret_values() tries both."""
    out: dict = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        out[name] = value
    return out


def _variants(value: str) -> set:
    found = {value, value.strip()}
    if " #" in value:
        bare = value.split(" #", 1)[0].strip().strip("\"'")
        found.add(bare)
    for v in list(found):
        found |= {quote(v, safe=""), quote_plus(v), json.dumps(v)[1:-1],
                  escape(v), escape(v, {'"': "&quot;", "'": "&apos;"})}
    return {v for v in found if len(v) >= MIN_VALUE_LEN and v.lower() not in _TRIVIAL_VALUES}


def secret_values(*sources: Mapping) -> list:
    """The strings to strike wherever they appear, longest first. *sources* are
    name → value mappings: the process environment and parsed .env files."""
    found: set = set()
    for source in sources:
        for name, value in source.items():
            value = str(value or "")
            if not value:
                continue
            if SECRET_NAME.search(str(name)):
                found |= _variants(value)
            url = re.search(r"://([^/\s@]+)@", value)
            if url:     # scheme://user:password@host, under any name
                password = url.group(1).partition(":")[2] or url.group(1)
                found |= _variants(password) | _variants(unquote(password))
    return sorted(found, key=lambda v: (-len(v), v))


def _whole(value: str) -> str:
    """*value* as a pattern that doesn't match inside a longer word or number."""
    head = _STARTS if value[0].isalnum() else ""
    tail = _ENDS if value[-1].isalnum() else ""
    if value[0].isdigit():
        head += r"(?<!\d[.,])"       # 2.1000 and 2,1000 are other numbers
    if value[-1].isdigit():
        tail += r"(?![.,]\d)"
    return head + re.escape(value) + tail


def _could_be_show_data(value: str) -> bool:
    """Short, a number or a single word: a show's files are full of those."""
    return (len(value) < SHOW_VALUE_LEN or _NUMBER.fullmatch(value) is not None
            or (value.isalpha() and len(value) <= MAX_WORD_LEN))


def _any_of(values: list, whole):
    """One pattern for all of *values*, longest first; those *whole* says so
    only as whole words. The first-character test in front spares a Pi trying
    every value at every position."""
    if not values:
        return None
    first = "".join(sorted({re.escape(v[0]) for v in values}))
    return re.compile(f"(?=[{first}])(?:" + "|".join(_whole(v) if whole(v) else re.escape(v) for v in values) + ")")


class Redactor:
    """Strikes the known *secrets* and anything shaped like one. *home* is
    written as ``~``, so the bundle doesn't carry the account's name in every
    path."""

    def __init__(self, secrets: Iterable[str] = (), home: str = ""):
        values = sorted((v for v in secrets if v), key=len, reverse=True)
        self._known = _any_of(values, lambda v: len(v) < SHORT_VALUE_LEN or _NUMBER.fullmatch(v) is not None)
        self._show = _any_of([v for v in values if not _could_be_show_data(v)], lambda v: True)
        self._home = home.rstrip("/") if home and home.rstrip("/") else ""

    def known(self, text: str) -> str:
        """Only the known values struck."""
        return self._known.sub(MARK, text) if self._known else text

    def show(self, text: str) -> str:
        """For a show's own files, which have to stay loadable: only the known
        values that can't be ordinary show data, and only whole."""
        return self._show.sub(MARK, text) if self._show else text

    def _line(self, line: str, long_tokens: bool) -> str:
        line = self.known(line)
        if len(line) > MAX_LINE:
            # At a space, so what's left holds no half of a word a pattern would have caught.
            line = line[:max(line.rfind(" ", 0, MAX_LINE), 0)] + " [cut]"
        if self._home:
            line = line.replace(self._home, "~")
        for pattern, repl in _RULES:
            line = pattern.sub(repl, line)
        line = _KEY_FORMATS.sub(MARK, line)
        line = _EMAIL.sub(lambda m: m.group(0) if m.group(0).endswith(_UNIT_SUFFIXES) else "[email]", line)
        if long_tokens:
            line = _LONG_TOKEN.sub(MARK, line)
        return line

    def text(self, text: str, *, long_tokens: bool = True) -> str:
        """Free text, line by line (a private key spans several)."""
        text = _PEM.sub(MARK, str(text))
        return "\n".join(self._line(line, long_tokens) for line in text.split("\n"))

    def data(self, value, *, long_tokens: bool = False):
        """A JSON-ready structure with every string redacted, and the value of a
        field named like a secret struck whole."""
        if isinstance(value, str):
            return self.text(value, long_tokens=long_tokens)
        if isinstance(value, dict):
            return {self.text(str(k), long_tokens=long_tokens):
                    MARK if v not in (None, "") and isinstance(v, str | int) and _SECRET_FIELD.search(str(k))
                    else self.data(v, long_tokens=long_tokens)
                    for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self.data(v, long_tokens=long_tokens) for v in value]
        return value

    def log_line(self, line: str) -> str:
        """One line of a service log. A JSON event the server wrote keeps only
        LOG_KEYS; anything else is redacted as free text."""
        start = line.find('{"')
        if start >= 0:
            try:
                event = json.loads(line[start:])
            except (ValueError, RecursionError):
                event = None
            if isinstance(event, dict) and "event" in event:
                kept = {k: self.data(v, long_tokens=True) for k, v in event.items() if k in LOG_KEYS}
                omitted = sorted(k for k in event if k not in LOG_KEYS)
                if omitted:
                    kept["omitted"] = self.data(omitted, long_tokens=True)
                return self.text(line[:start]) + json.dumps(kept, ensure_ascii=False, default=str)
        return self.text(line)

    def log(self, text: str) -> str:
        """A whole log: private keys first, then line by line."""
        return "\n".join(self.log_line(line) for line in _PEM.sub(MARK, str(text)).split("\n"))

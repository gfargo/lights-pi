"""QLC+ workspace (.qxw) bytes: the ``<!DOCTYPE Workspace>`` line (#434).

QLC+ 4.14 loads a workspace only if its DTD is named Workspace
(``App::loadXML`` and ``App::slotLoadDocFromMemory`` read up to the DTD and
drop anything else). ElementTree leaves the DOCTYPE out when it writes a
file, so every workspace the server saves goes through here. Pure: bytes in,
bytes out.
"""
import re
import xml.etree.ElementTree as ET

WORKSPACE_NS = "http://www.qlcplus.org/Workspace"
DOCTYPE = "<!DOCTYPE Workspace>"
DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>'

_HEAD = 4096
_BOM = b"\xef\xbb\xbf"
_DECL_RE = re.compile(rb"\A\s*<\?xml[^>]*\?>")
_ROOT_RE = re.compile(rb"<([A-Za-z_][\w.:-]*)")
_COMMENT_RE = re.compile(rb"<!--.*?-->", re.S)


def has_doctype(data: bytes) -> bool:
    return b"<!DOCTYPE" in data[:_HEAD]


def is_workspace(data: bytes) -> bool:
    """True if the first element is a (QLC+) Workspace."""
    head = _COMMENT_RE.sub(b"", data[:_HEAD])
    match = _ROOT_RE.search(head)
    return bool(match) and match.group(1).split(b":")[-1] == b"Workspace"


def with_doctype(data: bytes) -> bytes:
    """*data* with the DOCTYPE QLC+ needs. Unchanged if it already has a
    DOCTYPE or isn't a workspace."""
    if not data or has_doctype(data) or not is_workspace(data):
        return data
    bom = _BOM if data.startswith(_BOM) else b""
    body = data[len(bom):]
    decl = _DECL_RE.match(body)
    if decl:
        return bom + body[:decl.end()] + b"\n" + DOCTYPE.encode() + body[decl.end():]
    return bom + DECLARATION.encode() + b"\n" + DOCTYPE.encode() + b"\n" + body


def serialize(root, doctype: bool = True) -> bytes:
    """A workspace element tree as QLC+ wants it: declaration, DOCTYPE
    (unless *doctype* is False), the default namespace without a prefix,
    and a final newline."""
    ET.register_namespace("", WORKSPACE_NS)
    body = ET.tostring(root, encoding="unicode")
    head = f"{DECLARATION}\n{DOCTYPE}\n" if doctype else f"{DECLARATION}\n"
    return f"{head}{body}\n".encode()

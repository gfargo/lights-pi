"""Where the control server keeps its data.

``LIGHTS_DATA_DIR`` moves all of it. Unset, it is ``~/.qlcplus``, where QLC+
on the Pi keeps its own files too. Every module that stores something asks
here rather than building the path itself.
"""
from __future__ import annotations

import os
from pathlib import Path

ENV_VAR = "LIGHTS_DATA_DIR"


def data_dir(env=os.environ) -> Path:
    """The data directory. A relative ``LIGHTS_DATA_DIR`` is taken from the
    directory the server started in."""
    chosen = (env.get(ENV_VAR) or "").strip()
    if not chosen:
        return Path.home() / ".qlcplus"
    return Path(chosen).expanduser().absolute()


def data_path(*parts: str, env=os.environ) -> Path:
    """A file or folder inside the data directory."""
    return data_dir(env).joinpath(*parts)


def display(path: Path) -> str:
    """*path* as a message should show it: ``~/.qlcplus``, not the full home."""
    try:
        return f"~/{path.relative_to(Path.home()).as_posix()}"
    except ValueError:
        return str(path)

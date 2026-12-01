"""
Safe JSON state files for the paper books.

The scan thread, the live-mark loop and the web server all read and write
the same book files. Plain overwrites let a reader catch a half-written file,
which used to come back as a blank book and get saved over the real one.

- write_json_atomic: write a temp file, then swap it in, so readers only
  ever see the old file or the new one
- locked: one process-wide lock around every load / change / save, so two
  threads can't overwrite each other's changes
"""

from __future__ import annotations

import functools
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

LOCK = threading.RLock()
F = TypeVar("F", bound=Callable[..., Any])


def locked(fn: F) -> F:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with LOCK:
            return fn(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # Windows refuses the swap while another program (an editor, antivirus) has the file open.
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))

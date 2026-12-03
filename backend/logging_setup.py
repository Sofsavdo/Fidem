"""Log routing: INFO to stdout, WARNING and above to stderr.

Railway marks everything a process writes to stderr as severity "error".
Python's logging (and uvicorn's lifecycle lines) default to stderr, so the
dashboard showed every harmless line - "AI self-check: OK", "connection
open", "Application startup complete" - in red, and the real warnings were
lost among them. With this split, red means a warning or an error.
"""
from __future__ import annotations

import logging
import sys

FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


class _Below(logging.Filter):
    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < self.level


def configure(level: int = logging.INFO) -> None:
    fmt = logging.Formatter(FORMAT)
    out = logging.StreamHandler(sys.stdout)
    out.addFilter(_Below(logging.WARNING))
    out.setFormatter(fmt)
    err = logging.StreamHandler(sys.stderr)
    err.setLevel(logging.WARNING)
    err.setFormatter(fmt)
    root = logging.getLogger()
    root.handlers[:] = [out, err]
    root.setLevel(level)
    # uvicorn's lifecycle lines go through its own stderr handler; the access
    # log already writes to stdout and is left alone.
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers[:] = [out, err]
        lg.propagate = False

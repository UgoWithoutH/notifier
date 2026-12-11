"""Logging of the Trade Republic scripts: console + rotating file, a run summary and the traceback of any crash.

The file is <directory>/sync.log; every run appends to it.
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path
from typing import Callable

LOG_NAME = "sync.log"
FORMAT = "%(asctime)s - %(levelname)s - %(message)s"

log = logging.getLogger("portfolio")


class _Counter(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.warnings = 0
        self.errors = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.ERROR:
            self.errors += 1
        else:
            self.warnings += 1


def setup(directory: Path) -> tuple[_Counter, Path]:
    """Send every log record (ours and the libraries') to the console and to the log file."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / LOG_NAME
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    root.setLevel(logging.INFO)
    counter = _Counter()
    console = logging.StreamHandler(sys.stdout)
    file = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    for handler in (console, file):
        handler.setFormatter(logging.Formatter(FORMAT))
        root.addHandler(handler)
    root.addHandler(counter)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    return counter, path


def run_logged(directory: Path, title: str, action: Callable[[], int]) -> int:
    """Run action() with logging set up; any failure ends up in the log with its traceback. Returns the exit code."""
    counter, path = setup(directory)
    log.info("=== %s ===", title)
    try:
        code = action()
    except SystemExit as stop:
        code = stop.code
        if isinstance(code, str):
            log.error("%s", code)
            code = 1
        code = code or 0
    except KeyboardInterrupt:
        log.error("Interrompu par l'utilisateur.")
        code = 130
    except Exception:
        log.exception("Erreur inattendue : voir la trace ci-dessous")
        code = 2
    status = "ÉCHEC" if code or counter.errors else "avec avertissements" if counter.warnings else "OK"
    log.info(
        "=== Fin : %s (%d avertissement(s), %d erreur(s)) - journal complet : %s ===",
        status, counter.warnings, counter.errors, path,
    )
    return int(code) or (1 if counter.errors else 0)

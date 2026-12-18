"""Exclusive file lock shared by gnb and the standalone `runner.py` GN script.

Standard library only: the runner imports this file as a sibling module (it is shipped
next to it in the bundled resources too).
"""

import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def file_lock(path: Path, poll: float = 0.2):
    """Hold an exclusive lock on `path`, waiting for whoever holds it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt
            import time

            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            while True:  # LK_LOCK gives up after 10 s; wait like flock does
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(poll)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

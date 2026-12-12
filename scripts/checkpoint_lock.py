"""Serialize local checkpoint read/modify/replace operations across CLI processes."""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path


if os.name == "nt":
    def _try_lock(path: Path) -> int | None:
        # DELETE_ON_CLOSE also runs if the writer crashes. Never open a pre-existing file.
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY
        lock = path.with_name(path.name + ".writer-lock")
        try:
            return os.open(lock, flags, 0o600)
        except FileExistsError:
            return None
        except PermissionError as exc:
            # A delete-pending handle can produce a transient sharing violation.
            if getattr(exc, "winerror", None) == 32 or lock.exists():
                return None
            raise

else:
    import fcntl

    def _try_lock(path: Path) -> int | None:
        # Lock the existing file, or its directory during initial creation.
        # A previous writer may have replaced the file between open and flock.
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            creating = False
        except FileNotFoundError:
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            creating = True
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if creating:
                if not path.exists():
                    return fd
            elif os.path.samestat(os.fstat(fd), path.stat()):
                return fd
        except (BlockingIOError, FileNotFoundError):
            pass
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        return None


@contextmanager
def checkpoint_lock(path: Path, timeout: float = 5.0):
    """Hold until the final atomic save or error. A timeout never breaks a live lock."""
    if not path.name:
        raise IsADirectoryError(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while (fd := _try_lock(path)) is None:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"checkpoint busy: {path}")
        time.sleep(0.025)
    try:
        yield
    finally:
        os.close(fd)

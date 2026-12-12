"""Same-directory replacement and bounded, cross-process update locks."""
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .run_activity import _try_lock


def atomic_text(path: Path, text: str):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="." + path.name + ".",
                                     suffix=".tmp", delete=False) as handle:
        temp = Path(handle.name)
    try:
        temp.write_text(text, encoding="utf-8", newline="")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def locked_update(path: Path, timeout=5.0):
    # A stable sibling survives replacement of the data file. Removing the lock
    # file after unlocking would allow different writers to lock different files.
    lock = path.with_name(path.name + ".lock")
    with lock.open("a+b", buffering=0) as handle:
        deadline = time.monotonic() + timeout
        while not _try_lock(handle):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"等待文件更新锁超时 {path.name}")
            time.sleep(0.025)
        yield

"""用操作系统文件锁记录本项目仍在运行的任务。"""

import errno
import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path


CONSOLE_OWNER_ENV = "CXLAB_CONSOLE_OWNER"


@dataclass(frozen=True)
class ActiveRun:
    pid: int
    log: Path
    owner: str


def _directory(root: Path) -> Path:
    return root / "state" / "active_runs"


def _try_lock(record) -> bool:
    record.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(record.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(record.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


@contextmanager
def register_run(root: Path, log: Path):
    # 记录的第一个字节用于加锁，避免 Windows 读取元数据时碰到被锁住的区域。
    directory = _directory(root)
    record = None
    try:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            record = tempfile.NamedTemporaryFile(
                mode="w+b", dir=directory, suffix=".json", delete=False, buffering=0,
            )
            if not _try_lock(record):
                raise OSError("无法锁定任务记录")
            payload = {"pid": os.getpid(), "log": str(log), "owner": os.getenv(CONSOLE_OWNER_ENV, "")}
            record.seek(1)
            record.write(json.dumps(payload).encode("utf-8"))
        except OSError as exc:
            logging.getLogger("cxlab").warning("无法登记本次运行状态：%s", exc)
        yield
    finally:
        if record is not None:
            record.close()
            with suppress(OSError):
                Path(record.name).unlink(missing_ok=True)


def active_runs(root: Path) -> list[ActiveRun]:
    runs = []
    for path in _directory(root).glob("*.json"):
        try:
            # 创建文件后、登记进程取得首字节锁前，记录暂时为空。
            stat = path.stat()
            if stat.st_size == 0 and time.time() - stat.st_mtime < 30:
                continue
            with path.open("r+b", buffering=0) as record:
                if not _try_lock(record):
                    record.seek(1)
                    data = json.loads(record.read(65536))
                    log = Path(data["log"])
                    if log.is_absolute() and log.name.startswith("run_") and log.suffix == ".log":
                        runs.append(ActiveRun(int(data["pid"]), log, str(data["owner"])))
                    continue
            # 进程异常退出时，操作系统会释放锁。清理该次运行留下的记录。
            with suppress(OSError):
                path.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            continue
    return runs

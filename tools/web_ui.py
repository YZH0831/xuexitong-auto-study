# -*- coding: utf-8 -*-
"""学习通自动化助手 - 本地 Web 控制台后端（零第三方依赖）。

只监听 127.0.0.1；命令白名单；不暴露任意路径读写。
    .venv\\Scripts\\python.exe -u tools\\web_ui.py
"""
from __future__ import annotations

import errno
import glob
import hashlib
import http.client
import io
import json
import math
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from enum import Enum, auto
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple

try:
    import yaml
except ImportError:  # pragma: no cover - 仅极端缺依赖环境触发
    yaml = None  # type: ignore[assignment]  # 缺少 PyYAML 时控制台仍可报告错误

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
LOGS = ROOT / "logs"
OUTPUT = ROOT / "output"
PY = ROOT / ".venv" / "Scripts" / "python.exe"
CONFIG = ROOT / "config.yaml"

# pythonw 下父进程没有控制台，子进程必须显式禁止创建新控制台，否则会弹出黑框
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _win_flags() -> dict:
    """Windows 下隐藏子进程的控制台窗口（非 Windows 返回空参数）。"""
    return {"creationflags": NO_WINDOW} if os.name == "nt" else {}


def _child_env() -> dict:
    """强制子进程输出 UTF-8。

    pythonw 没有控制台，子进程的 stdout 会回落到系统 GBK(cp936)；
    中文课程名再按 UTF-8 解码就会变乱码。设这两个变量后全链路统一 UTF-8。
    """
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _decode_out(data) -> str:
    """兼容 UTF-8（新）与 GBK（旧环境 / 漏设变量）两种子进程输出。"""
    if isinstance(data, str):
        return data
    try:
        s = data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gbk", "replace")
    if s.count("\ufffd") > 3:
        try:
            return data.decode("gbk", "replace")
        except UnicodeDecodeError:
            pass
    return s

HTML = TOOLS / "web_ui.html"
CONSOLE_LOG = LOGS / "webui_console.log"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cxlab.run_activity import CONSOLE_OWNER_ENV, ActiveRun, active_runs
from cxlab.version import __version__

LOCK = threading.Lock()
START_LOCK = threading.Lock()   # 串行化 /api/run，防止连点同时起两个刷课进程
FETCH_LOCK = threading.Lock()
CONFIG_LOCK = threading.Lock()
PROC: subprocess.Popen | None = None
PROC_CMD = ""
PROC_START = 0.0
CONSOLE_OWNER = uuid.uuid4().hex
SERVER: ThreadingHTTPServer | None = None
LAST_HIT = time.time()
APP_TAG = "cx-console"
WINDOW_TITLE = "学习通自动化助手 · 控制台"
IDLE_EXIT_S = 30 * 60
CONSOLE_PORTS = range(8765, 8785)

EDGE_CANDIDATES = (
    Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Edge/Application/msedge.exe",
)


def fix_stdio():
    """pythonw.exe 下 sys.stdout/stderr 是 None，重定向到启动日志，避免 print 崩溃。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        LOGS.mkdir(exist_ok=True)
        f = open(LOGS / "webui_boot.log", "a", buffering=1, encoding="utf-8", errors="replace")
    except OSError:
        class _Null:
            def write(self, *a):
                return 0

            def flush(self):
                pass
        f = _Null()
    if sys.stdout is None:
        sys.stdout = f
    if sys.stderr is None:
        sys.stderr = f


def touch():
    global LAST_HIT
    LAST_HIT = time.time()


def edge_path() -> Path | None:
    for p in EDGE_CANDIDATES:
        if p and p.exists():
            return p
    return None


_LOCAL_URL_RE = re.compile(r"^http://127\.0\.0\.1:(\d{2,5})$")


class WindowState(Enum):
    UNAVAILABLE = auto()
    AVAILABLE = auto()
    FOREGROUND = auto()


def safe_console_url(url: str) -> str:
    """只接受控制台的本地地址。"""
    address = (url or "").strip()
    match = _LOCAL_URL_RE.fullmatch(address)
    return address if match and int(match.group(1)) in CONSOLE_PORTS else ""


def open_app_window(url: str) -> WindowState:
    """显示此项目的 Edge 控制台。由持有启动锁的调用方使用。"""
    address = safe_console_url(url)
    if not address:
        print(f"拒绝打开浏览器：目标不是合法的控制台地址 {url!r}")
        return WindowState.UNAVAILABLE
    from tools.windows_console_window import ConsoleWindows

    try:
        windows = ConsoleWindows()
        profile = LOGS / "edge-profile"
        window = windows.find(profile, WINDOW_TITLE)
        if not window and _start_edge(address, profile):
            deadline = time.monotonic() + 6.0
            while not window and time.monotonic() < deadline:
                time.sleep(0.15)
                window = windows.find(profile, WINDOW_TITLE)
        if not window:
            return WindowState.UNAVAILABLE
        return WindowState.FOREGROUND if windows.activate(window) else WindowState.AVAILABLE
    except (AttributeError, OSError) as exc:
        print(f"无法显示 Edge 控制台：{exc}")
        return WindowState.UNAVAILABLE


def _start_edge(url: str, profile: Path) -> bool:
    """用独立配置启动 Edge，保留日常浏览器会话。"""
    exe = edge_path()
    if not exe:
        print("未找到 Microsoft Edge。")
        return False
    profile.mkdir(parents=True, exist_ok=True)
    subprocess.Popen([
        str(exe),
        f"--user-data-dir={profile}",
        f"--app={url}",
        "--window-size=1460,960",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
    ])
    print(f"已请求 Edge 打开控制台：{url}")
    return True


def find_running() -> int:
    """已有同项目控制台在跑就返回端口（并行探测各端口，避免顺序超时拖慢启动）。"""
    me = str(ROOT).lower()

    def _probe(port: int) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.35)
        try:
            conn.request("GET", "/api/ping")
            response = conn.getresponse()
            if response.status == 200:
                data = json.loads(response.read(8192))
                if (isinstance(data, dict) and data.get("app") == APP_TAG
                        and str(data.get("root", "")).lower() == me):
                    return port
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        return 0

    with ThreadPoolExecutor(max_workers=10) as pool:
        for port in pool.map(_probe, CONSOLE_PORTS):
            if port:
                return port
    return 0


_MUTEX_HANDLE = None
_MUTEX_NAME = "Local\\CXConsole_" + hashlib.md5(
    str(ROOT).encode("utf-8", "ignore")).hexdigest()[:16]


def acquire_instance_mutex() -> bool:
    """进程级单实例锁：连点两次时后启动的进程直接切到已有窗口。

    ★ 2026-11-25 修复：原来用 ctypes.windll + kernel32.GetLastError()，
      但 ctypes.windll 默认不保留 Win32 last-error —— GetLastError() 恒为 0，
      于是 ERROR_ALREADY_EXISTS(183) 永远读不到，锁形同虚设，连点两次照样
      开第二个控制台（实测 6 个 pythonw 进程、多个端口）。
      正确做法：WinDLL(..., use_last_error=True) + ctypes.get_last_error()，
      并显式声明 argtypes/restype，避免 64 位下句柄/字符串被截断。
    """
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k.CreateMutexW.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        ctypes.set_last_error(0)
        h = k.CreateMutexW(None, False, _MUTEX_NAME)
        err = ctypes.get_last_error()
        if not h:
            return True  # 拿不到锁就退回端口探测逻辑
        if err == 183:  # ERROR_ALREADY_EXISTS：已有实例持有锁
            k.CloseHandle(h)
            return False
        _MUTEX_HANDLE = h   # 保持句柄存活到进程退出，锁才不会提前释放
        return True
    except Exception:  # noqa: BLE001
        return True


def wait_running_port(timeout: float = 8.0, process: subprocess.Popen | None = None) -> int:
    """等另一个实例把服务端口绑好，避免它还没起来就误判为没有实例。"""
    end = time.monotonic() + timeout
    while True:
        port = find_running()
        if port:
            return port
        if (process is not None and process.poll() not in (None, 0)) or time.monotonic() >= end:
            return 0
        time.sleep(0.2)


def launch_console(no_browser: bool, *, reuse_only: bool = False, report=print) -> int:
    """确认本地服务和所需窗口就绪后再返回。"""
    if os.name != "nt":
        report("控制台窗口启动器仅支持 Windows。")
        return 1
    import msvcrt

    try:
        if not HTML.is_file():
            report(f"[错误] 控制台页面缺失：{HTML}")
            return 1
        LOGS.mkdir(exist_ok=True)
        with (LOGS / "webui_launch.lock").open("a+b") as lock:
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            except OSError:
                report("[错误] 另一个控制台入口仍在启动，请稍后重试。")
                return 1
            return launch_locked(no_browser, reuse_only=reuse_only, report=report)
    except OSError as exc:
        report(f"[错误] 无法启动控制台：{exc}")
        return 1


def launch_desktop() -> int:
    """由桌面快捷方式通过 pythonw.exe 调用。"""
    if os.name != "nt":
        print("桌面入口仅支持 Windows。", file=sys.stderr)
        return 1
    import ctypes
    import traceback

    fix_stdio()
    notices = []

    def report(message: str):
        print(message)
        notices.append(message)

    try:
        code = launch_console(no_browser=False, report=report)
    except Exception:
        traceback.print_exc()
        code = 1
    if code or notices:
        message = "\n".join(notices) or "无法打开本地控制台。"
        if code:
            message += (
                f"\n\n启动日志：{LOGS / 'webui_boot.log'}\n"
                "也可以在项目目录运行 webui.bat 查看启动错误。"
            )
        flags = 0x10000 | (0x10 if code else 0x40)  # MB_SETFOREGROUND | MB_ICONERROR/MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(None, message, WINDOW_TITLE, flags)
    return code


def launch_locked(no_browser: bool, *, reuse_only: bool = False, report=print) -> int:
    port = wait_running_port() if reuse_only else find_running()
    boot_log = LOGS / "webui_boot.log"
    if reuse_only and not port:
        report("[错误] 已有控制台服务尚未就绪，请稍后重试。")
        return 1
    if not port:
        with boot_log.open("ab") as log:
            process = subprocess.Popen(
                [sys.executable, "-u", str(Path(__file__).resolve()), "--no-browser"],
                cwd=ROOT, env=_child_env(), stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, **_win_flags(),
            )
        port = wait_running_port(process=process)
        if not port:
            rc = process.poll()
            detail = "等待本地服务超时" if rc is None else f"后台进程退出，退出码 {rc}"
            report(f"[错误] {detail}。")
            return 1

    url = f"http://127.0.0.1:{port}"
    if no_browser:
        print(f"控制台地址：{url}")
        return 0
    window = open_app_window(url)
    if window is WindowState.UNAVAILABLE:
        report(f"[错误] Edge 控制台窗口未就绪。可手动打开：{url}")
        return 1
    if window is WindowState.AVAILABLE:
        report("Edge 控制台已打开。请从任务栏切换到该窗口。")
    return 0


class _JobSnapshot(NamedTuple):
    running: bool
    pid: int | None
    cmd: str
    started: float
    last_rc: int | None


def _job_snapshot() -> _JobSnapshot:
    """只读本控制台登记的任务。锁内只轮询一次，退出后只保留返回码。"""
    with LOCK:
        if PROC is None:
            return _JobSnapshot(False, None, "", 0.0, None)
        rc = PROC.poll()
        if rc is not None:
            return _JobSnapshot(False, None, "", 0.0, rc)
        return _JobSnapshot(True, PROC.pid, PROC_CMD, PROC_START, None)


def idle_watchdog():
    """窗口关掉后没人访问，30 分钟自动回收后台服务。"""
    while True:
        time.sleep(60)
        if _job_snapshot().running:
            touch()
            continue
        if time.time() - LAST_HIT > IDLE_EXIT_S and SERVER is not None:
            print("空闲超时，控制台自动退出")
            SERVER.shutdown()
            return

# 命令白名单：前端只能传这里的 key
CMDS = {
    "dry": ["--dry-run"],
    "run": [],
    "video": ["--only", "video"],
    "document": ["--only", "document"],
    "quiz": ["--only", "quiz"],
    "list": ["--list-courses"],
    "pick": ["--pick"],
}
CMD_LABEL = {
    "dry": "试运行", "run": "正式运行", "video": "只刷视频/音频",
    "document": "只处理文档", "quiz": "只做测验", "list": "列出课程", "pick": "交互选课",
}


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


LOG_SELECTION_LOCK = threading.Lock()
LOG_SELECTION: tuple[Path | None, float, Path | None] = (None, 0.0, None)


def newest_run_log() -> Path | None:
    global LOG_SELECTION
    with LOG_SELECTION_LOCK:
        directory, expires, latest = LOG_SELECTION
        if directory == LOGS and time.monotonic() < expires and (latest is None or _mtime(latest)):
            return latest
        files = (Path(path) for path in glob.glob(str(LOGS / "run_*.log")))
        latest = max(files, key=_mtime, default=None)
        # 状态和日志请求会在同一轮并发抵达。活动任务直接使用登记的日志。
        LOG_SELECTION = LOGS, time.monotonic() + 1.0, latest
        return latest


def tail_text(path: Path | None, n: int = 240) -> list[str]:
    if not path or n <= 0:
        return []
    try:
        with path.open("rb") as f:
            pos = f.seek(0, os.SEEK_END)
            # 每次轮询最多读 1 MiB。即使日志里有异常长的单行，也保留文件末尾。
            budget = 1024 * 1024
            chunks, breaks = [], 0
            while pos and budget and breaks <= n:
                size = min(pos, budget, 64 * 1024)
                pos -= size
                budget -= size
                f.seek(pos)
                chunk = f.read(size)
                chunks.append(chunk)
                breaks += chunk.count(b"\n")
        text = b"".join(reversed(chunks)).decode("utf-8", errors="replace")
        return io.StringIO(text, newline=None).readlines()[-n:]
    except OSError:
        return []


LOG_TAIL_LOCK = threading.Lock()
LOG_TAILS: dict[Path, tuple[tuple[int, ...], int, list[str]]] = {}
LOG_VIEW_LINES = 260


def _file_state(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _log_tail_snapshot(path: Path | None, n: int) -> tuple[tuple | None, list[str]]:
    """返回可比较的文件状态和尾部行。读取过程中发生变化时暂不缓存。"""
    if path is None or n <= 0:
        return (), []
    with LOG_TAIL_LOCK:
        try:
            state = _file_state(path)
        except FileNotFoundError:
            LOG_TAILS.pop(path, None)
            return (), []
        except OSError:
            return None, []
        cached = LOG_TAILS.get(path)
        if cached is not None:
            cached_state, cached_count, lines = cached
            if cached_state == state and cached_count >= n:
                return (path, *state), lines[-n:]
        # 状态和日志接口可以复用同一次读取，日志写入时由文件状态自动失效。
        count = max(n, LOG_VIEW_LINES)
        lines = tail_text(path, count)
        try:
            stable = _file_state(path) == state
        except OSError:
            stable = False
        if stable and (lines or state[2] == 0):
            LOG_TAILS[path] = state, count, lines
            if len(LOG_TAILS) > 4:
                LOG_TAILS.pop(next(iter(LOG_TAILS)))
            return (path, *state), lines[-n:]
        return None, lines[-n:]


def cached_tail_text(path: Path | None, n: int = 240) -> list[str]:
    return _log_tail_snapshot(path, n)[1]


def logs_payload(log: Path | None, n: int, after: str) -> dict:
    run_state, lines = _log_tail_snapshot(log, n)
    console_state, console = _log_tail_snapshot(CONSOLE_LOG, 40)
    filename = log.name if log else ""
    revision = ""
    if run_state is not None and console_state is not None:
        stamp = repr((filename, n, run_state, console_state)).encode("utf-8")
        revision = hashlib.sha256(stamp).hexdigest()
    if revision and revision == after:
        return {"revision": revision, "unchanged": True}
    return {"revision": revision, "file": filename, "lines": lines, "console": console}


def external_active(runs: list[ActiveRun] | None = None) -> bool:
    if runs is None:
        runs = active_runs(ROOT)
    return any(run.owner != CONSOLE_OWNER for run in runs)


def display_run_log(
    runs: list[ActiveRun] | None = None, *, managed_running: bool | None = None,
) -> Path | None:
    if runs is None:
        runs = active_runs(ROOT)
    if managed_running is None:
        managed_running = _job_snapshot().running
    own_logs = [run.log for run in runs if run.owner == CONSOLE_OWNER]
    if own_logs:
        return max(own_logs, key=_mtime)
    if managed_running:
        return None
    if runs:
        return max((run.log for run in runs), key=_mtime)
    return newest_run_log()


def parse_progress(lines: list[str]) -> dict:
    text = "".join(lines[-120:])
    progress = {"cur": 0, "total": 0, "pct": 0}
    for match in re.finditer(r"进度\s+(\d{1,10})/(\d{1,10})s\s*\((\d{1,3})%\)", text):
        current, total, percent = map(int, match.groups())
        if total and current <= total and percent <= 100:
            progress = {"cur": current, "total": total, "pct": percent}
    return progress


def version() -> str:
    return __version__


def status_payload() -> dict:
    job = _job_snapshot()
    runs = active_runs(ROOT)
    log = display_run_log(runs, managed_running=job.running)
    lines = cached_tail_text(log, 120)
    return {
        "running": job.running,
        "pid": job.pid,
        "cmd": job.cmd,
        "label": CMD_LABEL.get(job.cmd, job.cmd),
        "started": job.started,
        "last_rc": job.last_rc,
        "external": external_active(runs),
        "version": version(),
        "log_file": log.name if log else "",
        "log_mtime": _mtime(log) if log else 0,
        "progress": parse_progress(lines),
        "port": SERVER.server_address[1] if SERVER else 0,
    }


def start_job(cmd: str, force: bool = False, select: str = "", lessons: str = "") -> tuple[bool, str]:
    global PROC, PROC_CMD, PROC_START
    if cmd not in CMDS:
        return False, "未知命令"
    if not PY.exists():
        return False, "运行环境缺失，请先运行 setup.bat"
    # 连点「运行」按钮时两个 HTTP 线程会同时走到这里。原来只在 LOCK 里检查
    # PROC、却在外面才赋值，检查与赋值之间存在窗口，两个请求都能通过 →
    # 起两个 main.py、两个 Playwright 浏览器（表现为又弹出一个学习通）。
    # 用 START_LOCK 把「检查→建日志→拉起→登记」整段串行化。
    with START_LOCK:
        if _job_snapshot().running:
            return False, "已有任务在运行"
        if FETCH_LOCK.locked():
            return False, "正在拉取课程，请完成后再启动任务"
        if not force and external_active():
            return False, "检测到外部刷课实例正在运行，可能触发多终端顶号"
        try:
            LOGS.mkdir(exist_ok=True)
            fh = CONSOLE_LOG.open("w", encoding="utf-8", errors="replace")
        except OSError as e:
            return False, f"无法写控制台日志：{e}"
        argv = [str(PY), "-u", "main.py", "--config", "config.yaml"] + CMDS[cmd]
        if select.strip():
            argv += ["--select", select.strip()]
        if lessons.strip():
            argv += ["--lessons", lessons.strip()]
        try:
            kw: dict[str, Any] = {
                "cwd": str(ROOT), "stdin": subprocess.PIPE,
                "stdout": fh, "stderr": subprocess.STDOUT,
                "env": {**_child_env(), CONSOLE_OWNER_ENV: CONSOLE_OWNER},
            }
            if os.name == "nt":
                kw["creationflags"] = (NO_WINDOW
                                       | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
                kw["encoding"] = "utf-8"
            p = subprocess.Popen(argv, **kw)
        except OSError as e:
            fh.close()
            return False, f"启动失败：{e}"
        finally:
            try:
                fh.close()  # 子进程已继承句柄，父进程关闭避免文件长期被锁
            except OSError:
                pass
        with LOCK:
            PROC, PROC_CMD, PROC_START = p, cmd, time.time()
    return True, f"已启动：{CMD_LABEL[cmd]}"


def stop_job() -> tuple[bool, str]:
    with LOCK:
        p = PROC
    if p is None or p.poll() is not None:
        return False, "当前没有由控制台启动的任务"
    tree_stopped = False
    try:
        if os.name == "nt":
            # Windows：terminate() 本身就是硬杀（不会走 Python 的清理逻辑），
            # 且杀不掉 Playwright 拉起的浏览器子进程 → taskkill 连树清理，
            # 防浏览器野进程残留。旧文案"已发送停止指令"与行为不符，一并纠正。
            result = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(p.pid)],
                capture_output=True, timeout=15, creationflags=NO_WINDOW)
            tree_stopped = result.returncode == 0
        else:
            p.terminate()
        try:
            p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=8)
        if tree_stopped:
            return True, "已强制结束任务（连同其拉起的浏览器进程）"
        return True, "任务主进程已结束"
    except subprocess.TimeoutExpired:
        if p.poll() is not None:
            return True, "任务主进程已结束"
        return False, "停止任务超时，请刷新状态后重试"
    except OSError as e:
        return False, f"停止失败：{e}"


def run_doctor() -> str:
    try:
        r = subprocess.run([str(PY), "-u", "tools/doctor.py"], cwd=str(ROOT),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=45, env=_child_env(), **_win_flags())
        return _decode_out(r.stdout)
    except subprocess.TimeoutExpired:
        return "环境自检超时（45 秒）"
    except OSError as e:
        return f"无法运行自检：{e}"


COURSES_CACHE = ROOT / "state" / "courses_cache.json"
COURSES_TTL_S = 3600          # 缓存 1 小时；过期自动重拉，避免新加的课读不到
COURSE_RE = re.compile(r"^\s*\[\s*([A-Za-z0-9]+)\]\s+(.+?)\s{2,}\[(.+?)\]\s*(.*)$")
LOG_COURSE_RE = re.compile(r"^\s*\[([^\]]{2,10})\]\s+(.+?)\s+[—-]\s+(.+)$")
COURSE_STATUS = {"可处理", "状态未知", "已结束", "已退课", "已过截止日期", "未开课"}
LOG_PREFIX_RE = re.compile(r"^\S+\s+\[(?:INFO|WARNING|ERROR|DEBUG|CRITICAL)\]\s*")


def candidates_from_log() -> list[dict]:
    """从最近的运行日志里提取课程清单；最新日志还没写到课程段就往前翻。"""
    files = sorted((Path(f) for f in glob.glob(str(LOGS / "run_*.log"))),
                   key=_mtime, reverse=True)[:8]
    for p in files:
        out, seen = [], set()
        try:
            with p.open(encoding="utf-8", errors="replace") as lines:
                for raw in lines:
                    m = LOG_COURSE_RE.match(LOG_PREFIX_RE.sub("", raw))
                    if not m:
                        continue
                    status, name, reason = (part.strip() for part in m.groups())
                    if status not in COURSE_STATUS or not name or name in seen or len(name) > 40:
                        continue
                    seen.add(name)
                    out.append({"label": "", "name": name, "status": status,
                                "reason": reason, "course_id": ""})
                    if len(out) == 40:
                        break
        except OSError:
            continue
        if out:
            return out
    return []



def parse_courses(text: str) -> list[dict]:
    """解析 main.py --list-courses 的输出为结构化课程列表。"""
    items: list[dict] = []
    cur = None
    for line in text.splitlines():
        m = COURSE_RE.match(line)
        if m:
            cur = {"label": m.group(1), "name": m.group(2).strip(),
                   "status": m.group(3).strip(), "reason": m.group(4).strip(),
                   "course_id": ""}
            items.append(cur)
            continue
        m2 = re.search(r"courseId=(\S+)", line)
        if m2 and cur is not None:
            cur["course_id"] = m2.group(1)
    return items


def load_courses() -> dict:
    try:
        data = json.loads(COURSES_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        data = {}
    raw_items = data.get("items") if isinstance(data, dict) else None
    if isinstance(raw_items, list):
        items = []
        for item in raw_items:
            if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
                items.append({key: item.get(key) if isinstance(item.get(key), str) else ""
                              for key in ("label", "name", "status", "reason", "course_id")})
        if items:
            try:
                ts = float(data.get("ts") or 0)
            except (TypeError, ValueError, OverflowError):
                ts = 0
            if not math.isfinite(ts) or not 0 < ts <= time.time():
                ts = 0
            return {"ts": ts, "items": items, "source": "cache",
                    "need_refresh": not ts or len(items) != len(raw_items)}
    items = candidates_from_log()
    return {"ts": 0, "items": items, "source": "log" if items else "",
            "need_refresh": True}


def write_atomic(path: Path, data: bytes):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp_path = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            temp_path.replace(path)
        finally:
            tmp.close()
            temp_path.unlink(missing_ok=True)


def fetch_courses(force: bool = False) -> tuple[bool, str, list[dict]]:
    with START_LOCK:
        if _job_snapshot().running:
            return False, "请先等待当前任务结束，再拉取课程", []
        if not force and external_active():
            return False, "刷课实例正在运行，拉取课程要再开一个浏览器，容易触发多终端顶号。等这一轮跑完再拉。", []
        if not FETCH_LOCK.acquire(blocking=False):
            return False, "正在拉取课程，请勿重复提交", []
    try:
        return _fetch_courses()
    finally:
        FETCH_LOCK.release()


def _fetch_courses() -> tuple[bool, str, list[dict]]:
    try:
        r = subprocess.run([str(PY), "-u", "main.py", "--config", "config.yaml", "--list-courses"],
                           cwd=str(ROOT), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=240,
                           env={**_child_env(), CONSOLE_OWNER_ENV: CONSOLE_OWNER}, **_win_flags())
        text = _decode_out(r.stdout)
    except subprocess.TimeoutExpired:
        return False, "拉取超时（240 秒），请重试", []
    except OSError as e:
        return False, f"无法运行：{e}", []
    if r.returncode:
        return False, f"拉取课程进程异常退出（退出码 {r.returncode}）", []
    items = parse_courses(text)
    if not items:
        return False, "没有解析到课程，请确认已登录学习通（可能需要扫码）", []
    try:
        COURSES_CACHE.parent.mkdir(exist_ok=True)
        data = json.dumps({"ts": time.time(), "items": items}, ensure_ascii=False, indent=1)
        write_atomic(COURSES_CACHE, data.encode("utf-8"))
    except OSError:
        return True, f"已获取 {len(items)} 门课程，本次清单未能写入缓存", items
    return True, f"已获取 {len(items)} 门课程", items


def open_target(target: str) -> tuple[bool, str]:
    if target == "logs":
        path = LOGS
    elif target == "output":
        path = OUTPUT
    elif target == "key":
        path = ROOT / "SetDeepSeekKey.bat"
    elif target == "tiku":
        path = ROOT / "SetTiku.bat"
    elif target.startswith("report:"):
        name = Path(target.split(":", 1)[1]).name
        path = OUTPUT / name
        if not path.exists() or path.parent != OUTPUT:
            return False, "报告不存在"
    else:
        return False, "不允许的目标"
    if not path.exists():
        return False, "目标不存在"
    try:
        os.startfile(str(path))  # noqa: S606 - 本地控制台，白名单目录
        return True, "已打开"
    except OSError as e:
        return False, f"打开失败：{e}"


class Handler(BaseHTTPRequestHandler):
    server_version = "CXConsole/1.0"
    timeout = 8

    def log_message(self, fmt, *args):
        pass  # 静默，避免刷屏

    def _check_host(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost", "::1")

    def _check_fetch(self) -> bool:
        """拦浏览器跨站 POST：网页里的 no-cors 表单也能打到本地端口，
        会越权启动任务/改写配置。Sec-Fetch-Site 主流浏览器全量发送，
        缺失视为老客户端放行（same-origin=本页，none=地址栏直接打开）。
        """
        fs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        return fs in ("", "same-origin", "same-site", "none")

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8", errors="backslashreplace"),
                   "application/json; charset=utf-8")

    def _body(self) -> dict | None:
        try:
            if self.headers.get("Transfer-Encoding"):
                raise ValueError
            n = int(self.headers.get("Content-Length") or 0)
            if n == 0:
                return {}
            if n > 2_000_000:
                self._json({"ok": False, "message": "请求体超过大小限制"}, 413)
                return None
            if n < 0:
                raise ValueError
            raw = self.rfile.read(n)
            if len(raw) != n:
                raise ValueError
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError
            return parsed
        except TimeoutError:
            self._json({"ok": False, "message": "读取请求体超时"}, 408)
        except (ValueError, RecursionError):
            self._json({"ok": False, "message": "请求体必须是有效的 UTF-8 JSON 对象"}, 400)
        return None

    def do_GET(self):
        if not self._check_host():
            self._json({"error": "forbidden host"}, 403)
            return
        p = self.path.split("?", 1)[0]
        if p == "/api/ping":
            self._json({"app": APP_TAG, "root": str(ROOT),
                        "port": SERVER.server_address[1] if SERVER else 0})
            return
        touch()
        if p in ("/", "/index.html"):
            try:
                self._send(200, HTML.read_bytes(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, b"web_ui.html missing", "text/plain; charset=utf-8")
            return
        if p == "/api/status":
            self._json(status_payload())
            return
        if p == "/api/logs":
            n = 240
            after = ""
            q = self.path.split("?", 1)[1] if "?" in self.path else ""
            for kv in q.split("&"):
                if kv.startswith("n="):
                    try:
                        n = max(20, min(800, int(kv[2:])))
                    except ValueError:
                        pass
                elif kv.startswith("after="):
                    after = kv[6:]
            self._json(logs_payload(display_run_log(), n, after))
            return
        if p == "/api/config":
            try:
                self._json({"ok": True, "text": CONFIG.read_text(encoding="utf-8")})
            except UnicodeError:
                self._json({"ok": False, "message": "配置文件必须使用 UTF-8 编码"}, 422)
            except OSError as e:
                self._json({"ok": False, "message": str(e), "error": str(e)}, 500)
            return
        if p == "/api/courses":
            # ★ 2026-11-30：打开「选择课程」只读缓存/历史日志，绝不自动拉课程。
            #   以前这里会在缓存过期时后台跑 main.py --list-courses，Playwright
            #   随即打开一个可见的 Edge 学习通页 —— 用户还没选课就弹出浏览器。
            #   拉取一律走用户显式点击的 /api/courses/fetch。
            d = load_courses()
            ts = float(d.get("ts") or 0)
            stale = (not ts) or (time.time() - ts > COURSES_TTL_S)
            self._json({"items": d.get("items") or [], "ts": ts,
                        "source": d.get("source") or "",
                        "stale": bool(stale), "refreshing": FETCH_LOCK.locked(),
                        "need_refresh": bool(d.get("need_refresh"))})
            return
        if p == "/api/reports":
            items = []
            for path in OUTPUT.glob("*.md"):
                try:
                    info = path.stat()
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    items.append({"name": path.name, "size": info.st_size, "mtime": info.st_mtime})
            items.sort(key=lambda item: item["mtime"], reverse=True)
            self._json({"items": items[:30]})
            return
        if p == "/api/version":
            self._json({"version": version()})
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        touch()
        if not self._check_host():
            self._json({"error": "forbidden host"}, 403)
            return
        if not self._check_fetch():
            self._json({"error": "cross-site rejected"}, 403)
            return
        p = self.path.split("?", 1)[0]
        data = self._body()
        if data is None:
            return
        if p in ("/api/run", "/api/courses/fetch") and not isinstance(data.get("force", False), bool):
            self._json({"ok": False, "message": "force 必须是布尔值"}, 400)
            return
        if p == "/api/run":
            ok, msg = start_job(str(data.get("cmd", "")), bool(data.get("force")),
                                str(data.get("select") or ""), str(data.get("lessons") or ""))
            self._json({"ok": ok, "message": msg}, 200 if ok else 409)
            return
        if p == "/api/courses/fetch":
            ok, msg, items = fetch_courses(bool(data.get("force")))
            self._json({"ok": ok, "message": msg, "items": items}, 200 if ok else 409)
            return
        if p == "/api/stop":
            ok, msg = stop_job()
            self._json({"ok": ok, "message": msg})
            return
        if p == "/api/input":
            text = str(data.get("text", ""))
            with LOCK:
                proc = PROC
            if proc is None or proc.poll() is not None or proc.stdin is None:
                self._json({"ok": False, "message": "没有可接收输入的任务"}, 409)
                return
            try:
                proc.stdin.write(text + "\n")
                proc.stdin.flush()
                self._json({"ok": True})
            except (OSError, ValueError) as e:
                self._json({"ok": False, "message": str(e)}, 409)
            return
        if p == "/api/doctor":
            self._json({"ok": True, "text": run_doctor()})
            return
        if p == "/api/config":
            text = data.get("text")
            if not isinstance(text, str):
                self._json({"ok": False, "message": "内容为空"}, 400)
                return
            if yaml is None:
                self._json({"ok": False, "message": "缺少 PyYAML，请运行 setup.bat 修复后再保存"}, 503)
                return
            from cxlab.config import ConfigError, parse_config
            try:
                contents = text.encode("utf-8")
                parse_config(text, allow_empty=False)
            except (ConfigError, UnicodeError) as e:
                self._json({"ok": False, "message": f"配置未保存：{e}"}, 400)
                return
            try:
                from cxlab.backup import scrub_backup
                from cxlab.persistence import locked_update
                with CONFIG_LOCK, locked_update(CONFIG):
                    backup = ROOT / "config.yaml.webbak"
                    source = backup if backup.exists() else CONFIG
                    if source.exists():
                        original = source.read_bytes()
                        sanitized = scrub_backup(original.decode("utf-8")).encode("utf-8")
                        if source != backup or sanitized != original:
                            write_atomic(backup, sanitized)
                    write_atomic(CONFIG, contents)
                    message = "已保存，脱敏备份为 config.yaml.webbak" if backup.exists() else "已保存"
                self._json({"ok": True, "message": message})
            except ValueError:
                self._json({"ok": False, "message": "无法安全备份旧配置，未保存"}, 500)
            except OSError as e:
                self._json({"ok": False, "message": str(e)}, 500)
            return
        if p == "/api/open":
            ok, msg = open_target(str(data.get("target", "")))
            self._json({"ok": ok, "message": msg})
            return
        if p == "/api/shutdown":
            self._json({"ok": True, "message": "控制台服务已关闭"})
            if SERVER:
                threading.Thread(target=SERVER.shutdown, daemon=True).start()
            return
        self._json({"error": "not found"}, 404)


class ConsoleServer(ThreadingHTTPServer):
    def server_bind(self):
        if os.name == "nt":
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def bind_console_server() -> ThreadingHTTPServer:
    for port in CONSOLE_PORTS:
        try:
            return ConsoleServer(("127.0.0.1", port), Handler)
        except OSError as exc:
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES, 10048, 10013):
                raise
    raise OSError("8765-8784 没有可用端口")


def main() -> int:
    global SERVER
    fix_stdio()
    LOGS.mkdir(exist_ok=True)
    if not PY.exists():
        print("找不到 .venv\\Scripts\\python.exe，请先运行 setup.bat")
        return 1
    quiet = "--no-browser" in sys.argv
    # 诊断：每次启动都记一行，含时间戳与 pid，出问题时可直接看决策链
    print(f"[启动诊断] {time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} "
          f"argv={sys.argv[1:]} quiet={quiet}")
    if not acquire_instance_mutex() or find_running():
        if quiet or os.name != "nt":
            return 0
        return launch_console(no_browser=False, reuse_only=True)
    try:
        SERVER = bind_console_server()
    except OSError as exc:
        print(f"[错误] 控制台服务无法监听：{exc}")
        return 1
    port = SERVER.server_address[1]
    url = f"http://127.0.0.1:{port}"
    print("=" * 58)
    print("  学习通自动化助手 · 控制台已启动")
    print(f"  地址：{url}")
    print("=" * 58)
    touch()
    threading.Thread(target=idle_watchdog, daemon=True).start()
    if quiet:
        print("  --no-browser：不自动打开窗口")
    elif os.name == "nt":
        threading.Thread(
            target=launch_console,
            kwargs={"no_browser": False, "reuse_only": True},
            daemon=True,
        ).start()
    try:
        SERVER.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        pass
    finally:
        SERVER.server_close()
    return 0


if __name__ == "__main__":
    if "--desktop" in sys.argv:
        raise SystemExit(launch_desktop())
    if "--launch" in sys.argv:
        raise SystemExit(launch_console("--no-browser" in sys.argv))
    raise SystemExit(main())

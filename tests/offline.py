"""Process-local tripwires for accidental I/O, not a sandbox for untrusted code."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"


class ForbiddenIO(BaseException):
    """Business code frequently catches Exception. Isolation violations must escape."""


def clean_environment(home):
    # No inherited credentials, proxies, real browser profile or assistant CLI.
    keep = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "OS", "SYSTEMDRIVE",
        "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES", "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS", "LANG", "LC_ALL", "TZ", "PYTEST_CURRENT_TEST",
        "COVERAGE_FILE", "COVERAGE_RCFILE", "CXLAB_TEST_COVERAGE", "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    }
    for key in list(os.environ):
        if key.upper() not in keep:
            del os.environ[key]
    for key in ("HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR", "APPDATA", "LOCALAPPDATA",
                "WORKBUDDY_RESOURCES_PATH", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        os.environ[key] = str(home)
    os.environ.update(
        PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0", PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
    )
    tempfile.tempdir = str(home)
    sys.dont_write_bytecode = True


class Guard:
    active = True
    loopback = False
    children = ()
    writable = None

    def __init__(self, home):
        self.home = home.resolve()
        self.violations = []

    def deny(self, event):
        self.violations.append(event)
        raise ForbiddenIO(event)

    def check_path(self, name, write=False):
        if not isinstance(name, (str, bytes)) or os.fsdecode(name).lower() == os.devnull:
            return
        p = Path(os.path.realpath(name if isinstance(name, str) else os.fsdecode(name)))
        if p.is_relative_to(self.home):
            return
        if write and self.writable is not None and not p.is_relative_to(self.writable):
            self.deny("write outside temporary directory")
        if p.name.lower().startswith("config.yaml") or p.name.lower() in {
            "answers.json", "question_pool.json", "storage_state.json", "cookies", ".env",
        }:
            self.deny("private file")
        if p.is_relative_to(ROOT) and p.relative_to(ROOT).parts and (
            p.relative_to(ROOT).parts[0].lower() in {"logs", "output", "state"}
        ):
            self.deny("private directory")

    def audit(self, event, args):
        if not self.active:
            return
        if event == "open":
            self.check_path(args[0], args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
        elif event in {"os.remove", "os.mkdir", "os.rmdir", "os.rename"}:
            self.check_path(args[0], True)
            if event == "os.rename":
                self.check_path(args[1], True)
        elif event in {"os.listdir", "os.scandir"}:
            self.check_path(args[0])
        elif event in {"socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo",
                       "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"}:
            address = args[0] if event.startswith("socket.get") else args[-1]
            host = address[0] if isinstance(address, tuple) else address
            if not self.loopback or host != "127.0.0.1":
                self.deny(event)
        elif event in {"os.system", "os.startfile", "os.exec", "urllib.Request",
                       "webbrowser.open"}:
            self.deny(event)
        # Python 3.13 can emit both events for one approved subprocess.
        elif event in {"subprocess.Popen", "os.posix_spawn"}:
            executable, command = args[:2]
            if executable is None:
                # Windows sends the command line instead of an executable.
                executable = command.split('"')[1] if command.startswith('"') else command.split()[0]
            if Path(os.fsdecode(executable)).name.lower() not in self.children:
                self.deny("unapproved child")

    def install(self):
        import playwright.sync_api as sync_api
        import playwright.async_api as async_api
        import urllib.request
        import webbrowser

        # On older Windows Python, JUnit's platform.node() calls cmd /c ver.
        # Populate the standard library cache before restricting child processes.
        if sys.platform == "win32" and sys.version_info[:2] == (3, 10):
            import platform
            platform.node()

        def blocked(*args, **kwargs):
            self.deny("browser or URL access")

        # Patch before importing the modules under test, including legacy scripts.
        self.originals = [(sync_api, "sync_playwright"), (async_api, "async_playwright"),
                          (urllib.request, "urlopen"), (webbrowser, "open")]
        self.originals = [(module, key, getattr(module, key)) for module, key in self.originals]
        for module, key, _ in self.originals:
            setattr(module, key, blocked)
        sys.addaudithook(self.audit)

    def restore(self):
        self.active = False
        for module, key, value in self.originals:
            setattr(module, key, value)

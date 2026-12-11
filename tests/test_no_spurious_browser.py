"""Behavioral tests for the local console browser and launcher."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
import ctypes
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import web_ui  # noqa: E402
from tools.windows_console_window import ConsoleWindows  # noqa: E402


URL = "http://127.0.0.1:8765"


class BrowserLaunchTests(unittest.TestCase):
    def test_invalid_urls_never_launch_a_browser(self):
        for url in ("", "   ", "https://example.com", "http://localhost:8765",
                    "http://127.0.0.1:1234", URL + "/path",
                    URL + "\nhttp://example.com", "file:///C:/Windows"):
            with self.subTest(url=url), patch("tools.windows_console_window.ConsoleWindows") as api, \
                    patch.object(web_ui.subprocess, "Popen") as popen, patch("webbrowser.open") as default:
                self.assertIs(web_ui.open_app_window(url), web_ui.WindowState.UNAVAILABLE)
                api.assert_not_called()
                popen.assert_not_called()
                default.assert_not_called()

    def test_valid_url_waits_for_its_profile_window_and_reuses_it(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(web_ui, "LOGS", Path(directory)), \
                patch("tools.windows_console_window.ConsoleWindows") as api, \
                patch.object(web_ui, "edge_path", return_value=Path("C:/fake/msedge.exe")), \
                patch.object(web_ui.time, "sleep"), patch.object(web_ui.subprocess, "Popen") as popen:
            windows = api.return_value
            windows.find.side_effect = [None, 432, 432]
            windows.activate.return_value = True
            self.assertIs(web_ui.open_app_window(URL), web_ui.WindowState.FOREGROUND)
            self.assertIs(web_ui.open_app_window(URL), web_ui.WindowState.FOREGROUND)
            popen.assert_called_once()
            self.assertIn("--app=" + URL, popen.call_args.args[0])
            self.assertIn(f"--user-data-dir={Path(directory) / 'edge-profile'}", popen.call_args.args[0])
            windows.activate.assert_called_with(432)

    def test_existing_window_that_cannot_take_focus_does_not_relaunch(self):
        with patch("tools.windows_console_window.ConsoleWindows") as api, \
                patch.object(web_ui.subprocess, "Popen") as popen:
            api.return_value.find.return_value = 432
            api.return_value.activate.return_value = False
            self.assertIs(web_ui.open_app_window(URL), web_ui.WindowState.AVAILABLE)
            popen.assert_not_called()

    def test_edge_process_start_alone_does_not_report_window_ready(self):
        with patch("tools.windows_console_window.ConsoleWindows") as api, \
                patch.object(web_ui, "_start_edge", return_value=True), \
                patch.object(web_ui.time, "monotonic", side_effect=(0, 7)):
            api.return_value.find.return_value = None
            self.assertIs(web_ui.open_app_window(URL), web_ui.WindowState.UNAVAILABLE)

    def test_unavailable_edge_never_opens_default_browser(self):
        with patch("tools.windows_console_window.ConsoleWindows") as api, \
                patch.object(web_ui, "edge_path", return_value=None), patch("webbrowser.open") as default:
            api.return_value.find.return_value = None
            self.assertIs(web_ui.open_app_window(URL), web_ui.WindowState.UNAVAILABLE)
            default.assert_not_called()

    def test_competing_entry_requires_a_confirmed_service_to_open_window(self):
        report = Mock()
        with patch.object(web_ui, "wait_running_port", return_value=0), \
                patch.object(web_ui, "open_app_window") as show, patch.object(web_ui.subprocess, "Popen") as popen:
            self.assertEqual(web_ui.launch_locked(False, reuse_only=True, report=report), 1)
            show.assert_not_called()
            popen.assert_not_called()
        self.assertIn("尚未就绪", report.call_args.args[0])

    def test_competing_entry_reuses_confirmed_service_and_reports_background_window(self):
        report = Mock()
        with patch.object(web_ui, "wait_running_port", return_value=8765), \
                patch.object(web_ui, "open_app_window", return_value=web_ui.WindowState.AVAILABLE) as show, \
                patch.object(web_ui.subprocess, "Popen") as popen:
            self.assertEqual(web_ui.launch_locked(False, reuse_only=True, report=report), 0)
            show.assert_called_once_with(URL)
            popen.assert_not_called()
        self.assertIn("任务栏", report.call_args.args[0])

    def test_window_failure_report_contains_usable_local_address(self):
        report = Mock()
        with patch.object(web_ui, "find_running", return_value=8765), \
                patch.object(web_ui, "open_app_window", return_value=web_ui.WindowState.UNAVAILABLE):
            self.assertEqual(web_ui.launch_locked(False, report=report), 1)
        self.assertIn(URL, report.call_args.args[0])

    def test_explicit_no_browser_mode_leaves_window_alone(self):
        with patch.object(web_ui, "find_running", return_value=8765), \
                patch.object(web_ui, "open_app_window") as show:
            self.assertEqual(web_ui.launch_locked(True), 0)
            show.assert_not_called()


class OwnershipTests(unittest.TestCase):
    def windows_api(self, user32):
        self.enter_patch(patch.object(ctypes, "WinDLL", return_value=user32, create=True))
        self.enter_patch(patch.object(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, create=True))
        return ConsoleWindows()

    def enter_patch(self, mock_patch):
        # unittest.TestCase.enterContext is available in Python 3.11 and later.
        value = mock_patch.start()
        self.addCleanup(mock_patch.stop)
        return value

    def test_same_title_window_from_a_different_profile_is_skipped(self):
        user32 = Mock()
        user32.FindWindowExW.return_value = 100
        user32.IsWindowVisible.return_value = True

        def set_pid(window, out):
            out._obj.value = {100: 7, 101: 14, 102: 7, 103: 7}[window]
            return 1

        def set_class(window, out, _size):
            out.value = "Chrome_WidgetWin_1" if window != 102 else "Chrome_WidgetWin_0"
            return len(out.value)

        def set_title(_window, out, _size):
            out.value = web_ui.WINDOW_TITLE
            return len(out.value)

        def enumerate_windows(callback, argument):
            for handle in (101, 102, 103):
                if not callback(handle, argument):
                    break
            return True

        user32.GetWindowThreadProcessId.side_effect = set_pid
        user32.GetClassNameW.side_effect = set_class
        user32.GetWindowTextW.side_effect = set_title
        user32.EnumWindows.side_effect = enumerate_windows

        profile = Path("C:/test-profile")
        self.assertEqual(self.windows_api(user32).find(profile, web_ui.WINDOW_TITLE), 103)
        self.assertEqual(user32.FindWindowExW.call_args.args[2:], ("Chrome_MessageWindow", str(profile)))

    def test_matching_title_alone_is_insufficient_without_profile_owner(self):
        user32 = Mock()
        user32.FindWindowExW.return_value = None
        self.assertIsNone(self.windows_api(user32).find(Path("C:/test-profile"), web_ui.WINDOW_TITLE))
        user32.EnumWindows.assert_not_called()

    def test_denied_foreground_restores_and_flashes_without_reporting_success(self):
        user32 = Mock()
        user32.IsIconic.return_value = True
        user32.GetForegroundWindow.return_value = 17
        user32.SetForegroundWindow.return_value = False
        with patch("tools.windows_console_window.time.monotonic", side_effect=(0, 1)):
            self.assertFalse(self.windows_api(user32).activate(432))
        user32.ShowWindowAsync.assert_called_once_with(432, 9)
        user32.FlashWindow.assert_called_once_with(432, True)

    def test_actual_foreground_handle_confirms_activation(self):
        user32 = Mock()
        user32.IsIconic.return_value = False
        user32.GetForegroundWindow.side_effect = [17, 432]
        self.assertTrue(self.windows_api(user32).activate(432))
        user32.SetForegroundWindow.assert_called_once_with(432)
        user32.ShowWindowAsync.assert_not_called()
        user32.FlashWindow.assert_not_called()


class ConsoleEntryTests(unittest.TestCase):
    def test_only_one_job_starts_when_two_requests_arrive(self):
        entered = threading.Event()
        release = threading.Event()

        def create_process(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return Mock(poll=Mock(return_value=None), pid=123)

        with tempfile.TemporaryDirectory() as directory, \
                patch.multiple(web_ui, LOGS=Path(directory), CONSOLE_LOG=Path(directory) / "console.log",
                               PY=Path(sys.executable), PROC=None, PROC_CMD="", PROC_START=0.0), \
                patch.object(web_ui, "external_active", return_value=False), \
                patch.object(web_ui.subprocess, "Popen", side_effect=create_process) as popen, \
                ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(web_ui.start_job, "dry")
            try:
                self.assertTrue(entered.wait(2))
                second = pool.submit(web_ui.start_job, "dry")
                with self.assertRaises(TimeoutError):
                    second.result(timeout=0.1)
            finally:
                release.set()
            self.assertTrue(first.result(timeout=3)[0])
            self.assertFalse(second.result(timeout=3)[0])
            popen.assert_called_once()

    def test_opening_course_selection_uses_cache_without_starting_browser(self):
        request = web_ui.Handler.__new__(web_ui.Handler)
        request.path = "/api/courses"
        request.headers = {"Host": "127.0.0.1"}
        request._json = Mock()
        cache = {"ts": 0, "items": [{"name": "测试课"}], "source": "log", "need_refresh": True}
        with patch.object(web_ui, "load_courses", return_value=cache), \
                patch.object(web_ui, "fetch_courses") as fetch, \
                patch.object(web_ui.subprocess, "Popen") as popen:
            request.do_GET()
            fetch.assert_not_called()
            popen.assert_not_called()
        response = request._json.call_args.args[0]
        self.assertTrue(response["stale"])
        self.assertFalse(response["refreshing"])


if __name__ == "__main__":
    unittest.main()

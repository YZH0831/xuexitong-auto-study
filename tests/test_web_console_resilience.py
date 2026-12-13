"""在本机临时目录和回环地址验证控制台的故障处理。"""

import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "tools"))
import web_ui as ui  # noqa: E402


class ConsoleResilienceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        state = patch.multiple(
            ui, ROOT=self.root, OUTPUT=self.root, LOGS=self.root,
            CONFIG=self.root / "config.yaml", COURSES_CACHE=self.root / "courses.json",
            CONSOLE_LOG=self.root / "console.log", PROC=None, PY=Path(sys.executable),
            SERVER=ui.ConsoleServer(("127.0.0.1", 0), ui.Handler),
        )
        state.start()
        self.addCleanup(state.stop)
        self.addCleanup(ui.SERVER.server_close)
        self.addCleanup(ui.SERVER.shutdown)
        threading.Thread(target=ui.SERVER.serve_forever, args=(0.02,), daemon=True).start()

    def request(self, path, method="GET", body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", ui.SERVER.server_port, timeout=5)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def post(self, path, data):
        return self.request(path, "POST", json.dumps(data))

    def begin_run_fixture(self, log, owner=""):
        child = subprocess.Popen(
            [sys._base_executable, "-c",
             "from cxlab.run_activity import register_run; from pathlib import Path; import sys\n"
             "with register_run(Path(sys.argv[1]), Path(sys.argv[2])): sys.stdin.buffer.read(1)\n",
             str(self.root), str(log)],
            cwd=PROJECT, stdin=subprocess.PIPE, env={**ui._child_env(), ui.CONSOLE_OWNER_ENV: owner},
            **ui._win_flags(),
        )

        def cleanup():
            child.stdin.close()
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)

        self.addCleanup(cleanup)
        until = time.monotonic() + 5
        while time.monotonic() < until and child.poll() is None:
            if any(run.pid == child.pid for run in ui.active_runs(self.root)):
                return child
            time.sleep(0.02)
        self.fail("任务测试进程未能登记运行状态")

    def test_recent_finished_log_does_not_block_restart(self):
        (self.root / "run_previous.log").write_text("completed\n", encoding="utf-8")
        finished = Mock()
        finished.poll.return_value = 0
        with patch.object(ui, "PROC", finished), patch.object(ui.subprocess, "Popen") as launch:
            code, data = self.request("/api/status")
            self.assertEqual(code, 200)
            self.assertFalse(data["external"])
            self.assertEqual(data["last_rc"], 0)
            self.assertEqual(self.post("/api/run", {"cmd": "dry"})[0], 200)
            self.assertEqual(launch.call_args.kwargs["env"][ui.CONSOLE_OWNER_ENV], ui.CONSOLE_OWNER)

    def test_external_run_uses_its_registered_log_until_exit(self):
        log = self.root / "custom" / "run_external.log"
        log.parent.mkdir()
        log.write_text("进度 1/2s (50%)", encoding="utf-8")
        (self.root / "run_newer.log").write_text("unrelated", encoding="utf-8")
        process = self.begin_run_fixture(log)
        status = self.request("/api/status")[1]
        self.assertTrue(status["external"])
        self.assertEqual(status["log_file"], log.name)
        self.assertEqual(status["progress"]["pct"], 50)
        with patch.object(ui.subprocess, "Popen") as launch:
            self.assertEqual(self.post("/api/run", {"cmd": "dry"})[0], 409)
            launch.assert_not_called()
        process.kill()
        process.wait(timeout=5)
        self.assertFalse(self.request("/api/status")[1]["external"])
        self.assertFalse(list((self.root / "state" / "active_runs").glob("*.json")))

    def test_local_run_has_priority_and_cleans_up_its_record(self):
        local_log = self.root / "run_local.log"
        local_log.write_text("local", encoding="utf-8")
        external_log = self.root / "run_external.log"
        external_log.write_text("external", encoding="utf-8")
        local = self.begin_run_fixture(local_log, ui.CONSOLE_OWNER)
        self.begin_run_fixture(external_log)
        with patch.object(ui, "PROC", local):
            self.assertEqual(self.request("/api/status")[1]["log_file"], local_log.name)
            local.stdin.close()
            self.assertEqual(local.wait(timeout=5), 0)
            self.assertEqual(self.request("/api/status")[1]["log_file"], external_log.name)

    def test_log_tails_and_progress(self):
        path = self.root / "run_test.log"
        lines = ["空行后是中文", "", "09:00:20 [INFO] 进度 5/10s (50%)", "进度 999/1s (999%)"]
        first_chunk = ("长日志示例" * 32000 + "\r\n").encode("utf-8")
        path.write_bytes(first_chunk + "\r\n".join(lines).encode("utf-8"))
        self.assertEqual(ui.tail_text(path, 4), [line + "\n" for line in lines[:-1]] + [lines[-1]])
        self.assertEqual(ui.tail_text(path, 0), [])
        code, status = self.request("/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(status["progress"], {"cur": 5, "total": 10, "pct": 50})
        code, logs = self.request("/api/logs?n=100000")
        self.assertEqual(code, 200)
        self.assertEqual(logs["lines"][-1], lines[-1])
        path.write_bytes(b"x" * (2 * 1024 * 1024) + b"end")
        self.assertEqual(len(ui.tail_text(path, 1)[0]), 1024 * 1024)
        self.assertTrue(ui.tail_text(path, 1)[0].endswith("end"))
        path.unlink()
        self.assertEqual(ui.tail_text(path), [])

    def test_status_and_log_poll_share_a_historical_selection(self):
        (self.root / "run_history.log").write_text("history\n", encoding="utf-8")
        with patch.object(ui.glob, "glob", wraps=ui.glob.glob) as scan:
            self.assertEqual(self.request("/api/status")[1]["log_file"], "run_history.log")
            self.assertEqual(self.request("/api/logs")[1]["file"], "run_history.log")
        scan.assert_called_once()

    def test_partial_cache_and_log_fallback(self):
        for timestamp in ("broken", float("nan"), time.time() + 3600):
            with self.subTest(timestamp=timestamp):
                ui.COURSES_CACHE.write_text(json.dumps({
                    "ts": timestamp, "items": [None, 1, {"name": "测试课", "status": []}],
                }), encoding="utf-8")
                code, response = self.request("/api/courses")
                self.assertEqual(code, 200)
                self.assertEqual([entry["name"] for entry in response["items"]], ["测试课"])
                self.assertEqual(response["items"][0]["status"], "")
                self.assertTrue(response["stale"])
        ui.COURSES_CACHE.write_bytes(b"\xff")
        (self.root / "run_test.log").write_text(
            "09:00:01 [INFO] [可处理] 历史课程 — 测试原因\n", encoding="utf-8",
        )
        code, response = self.request("/api/courses")
        self.assertEqual(code, 200)
        self.assertEqual(response["source"], "log")
        self.assertEqual(response["items"][0]["name"], "历史课程")

    def test_untrusted_requests_cannot_read_config_or_start_jobs(self):
        ui.CONFIG.write_text("{}", encoding="utf-8")
        with patch.object(ui, "start_job", return_value=(True, "ok")) as start:
            self.assertEqual(self.request("/api/config", headers={"Host": "outside.invalid"})[0], 403)
            body = json.dumps({"cmd": "dry"})
            for headers in ({"Host": "outside.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
                code, result = self.request("/api/run", "POST", body, headers)
                self.assertEqual(code, 403)
                self.assertIn("error", result)
            start.assert_not_called()
            code, result = self.request("/api/run", "POST", body, {"Sec-Fetch-Site": "same-origin"})
            self.assertEqual((code, result["ok"]), (200, True))
            start.assert_called_once()
        self.assertEqual(ui.CONFIG.read_text(encoding="utf-8"), "{}")

    def test_bad_requests_do_not_fetch_or_start(self):
        with patch.object(ui, "_fetch_courses") as fetch, patch.object(ui, "start_job") as run:
            for body in (b"{", b"[]", b"\xff", b'{"force":"false"}'):
                for route in ("/api/run", "/api/courses/fetch"):
                    self.assertEqual(self.request(route, "POST", body)[0], 400)
            self.assertEqual(self.request(
                "/api/courses/fetch", "POST", b"", {"Content-Length": "2000001"},
            )[0], 413)
            with patch.object(ui.Handler, "timeout", 0.1):
                self.assertEqual(self.request(
                    "/api/courses/fetch", "POST", b"{", {"Content-Length": "2"},
                )[0], 408)
            fetch.assert_not_called()
            run.assert_not_called()
        self.assertEqual(self.request("/api/status")[0], 200)

    def test_config_validation_and_backup(self):
        original = "course:\n  name_contains: 示例课程\n".encode("utf-8")
        ui.CONFIG.write_bytes(original)
        for text in ("course: [", "course: []", "course: {lesson_selection: 3}",
                     "account: {login_method: password}", "quiz: {on_unknown: typo}"):
            self.assertEqual(self.post("/api/config", {"text": text})[0], 400)
            self.assertEqual(ui.CONFIG.read_bytes(), original)
        backup = self.root / "config.yaml.webbak"
        self.assertFalse(backup.exists())
        for name, llm in (("修改后课程", "null"), ("再次修改", "false")):
            text = f"course: {{name_contains: {name}}}\nquiz: {{llm: {llm}}}\n"
            self.assertEqual(self.post("/api/config", {"text": text})[0], 200)
            self.assertEqual(ui.CONFIG.read_text(encoding="utf-8"), text)
            self.assertEqual(backup.read_bytes(), original)
        before = ui.CONFIG.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError("test lock")):
            self.assertEqual(self.post("/api/config", {"text": "{}\n"})[0], 500)
        self.assertEqual(ui.CONFIG.read_bytes(), before)
        ui.CONFIG.write_bytes(b"\xff")
        self.assertEqual(self.request("/api/config")[0], 422)

    def test_reports_skip_unavailable_files(self):
        older = self.root / "older.md"
        newer = self.root / "newer.md"
        missing = self.root / "removed.md"
        (self.root / "directory.md").mkdir()
        for report in (older, newer, missing):
            report.write_bytes(b"report")
        now = time.time()
        os.utime(older, (now - 60, now - 60))
        original_stat = Path.stat

        def report_stat(path, *args, **kwargs):
            if path == missing:
                raise FileNotFoundError(path)
            return original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", report_stat):
            code, data = self.request("/api/reports")
        self.assertEqual(code, 200)
        self.assertEqual([(item["name"], item["size"]) for item in data["items"]],
                         [("newer.md", 6), ("older.md", 6)])

    @unittest.skipUnless(sys.platform == "win32", "Windows taskkill regression")
    def test_stop_timeout_returns_a_response(self):
        process = Mock(pid=42)
        process.poll.return_value = None
        with patch.object(ui, "PROC", process), patch.object(
            ui.subprocess, "run", side_effect=subprocess.TimeoutExpired("taskkill", 15),
        ):
            code, data = self.post("/api/stop", {})
        self.assertEqual(code, 200)
        self.assertFalse(data["ok"])
        self.assertIn("超时", data["message"])

    @unittest.skipUnless(sys.platform == "win32", "Windows taskkill regression")
    def test_stop_waits_for_fallback_kill(self):
        process = Mock(pid=42)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("task", 8), 1]
        with patch.object(ui, "PROC", process), patch.object(
            ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 1),
        ):
            code, data = self.post("/api/stop", {})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["message"], "任务主进程已结束")
        process.kill.assert_called_once_with()
        self.assertEqual(process.wait.call_count, 2)

    @unittest.skipUnless(sys.platform == "win32", "Windows desktop launcher")
    def test_desktop_launcher_uses_the_gui_path(self):
        with patch.object(ui, "fix_stdio") as redirect, patch.object(
            ui, "launch_console", return_value=0,
        ) as launch, patch("ctypes.windll") as win32:
            self.assertEqual(ui.launch_desktop(), 0)
        redirect.assert_called_once()
        launch.assert_called_once()
        self.assertFalse(launch.call_args.kwargs["no_browser"])
        win32.user32.MessageBoxW.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows desktop launcher")
    def test_desktop_launcher_shows_a_dialog_when_startup_fails(self):
        with patch.object(ui, "fix_stdio"), patch.object(
            ui, "launch_console", return_value=1,
        ), patch("ctypes.windll") as win32:
            self.assertEqual(ui.launch_desktop(), 1)
        win32.user32.MessageBoxW.assert_called_once()
        self.assertIn("webui_boot.log", win32.user32.MessageBoxW.call_args.args[1])

    def test_course_fetch_serializes_with_task_launch(self):
        entered = threading.Event()
        release = threading.Event()
        output = "[A] 测试课程  [可处理] 示例\n    courseId=123\n".encode("utf-8")

        def fake_child(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return subprocess.CompletedProcess(args[0], 0, stdout=output)

        with patch.object(ui.subprocess, "run", side_effect=fake_child) as child:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.post, "/api/courses/fetch", {})
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(self.post("/api/courses/fetch", {"force": True})[0], 409)
                    self.assertEqual(self.post("/api/run", {"cmd": "dry", "force": True})[0], 409)
                finally:
                    release.set()
                code, response = pending.result(timeout=4)
            self.assertEqual(code, 200)
            self.assertEqual(response["items"][0]["course_id"], "123")
            child.assert_called_once()
        with patch.object(ui.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 9, stdout=output)):
            code, response = self.post("/api/courses/fetch", {})
            self.assertEqual(code, 409)
            self.assertIn("退出码 9", response["message"])
            self.assertEqual(self.request("/api/courses")[1]["items"][0]["course_id"], "123")

    def test_cli_rejects_invalid_settings_before_launch(self):
        ui.CONFIG.write_text("browser: false\n", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(PROJECT / "tests/script_worker.py"), "invalid_cli",
             "--config", str(ui.CONFIG), "--dry-run"],
            capture_output=True, timeout=20,
            env=ui._child_env(),
        )
        stderr = result.stderr.decode("utf-8")
        self.assertEqual(result.returncode, 1)
        self.assertIn("browser 必须是 YAML 字典", stderr)
        self.assertNotIn("Traceback", stderr)


if __name__ == "__main__":
    unittest.main()

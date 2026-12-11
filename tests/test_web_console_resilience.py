"""在本机临时目录和回环地址验证控制台的故障处理。"""

import http.client
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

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
            [sys.executable, str(PROJECT / "main.py"), "--config", str(ui.CONFIG), "--dry-run"],
            capture_output=True, timeout=20,
            env=ui._child_env(),
        )
        stderr = result.stderr.decode("utf-8")
        self.assertEqual(result.returncode, 1)
        self.assertIn("browser 必须是 YAML 字典", stderr)
        self.assertNotIn("Traceback", stderr)


if __name__ == "__main__":
    unittest.main()

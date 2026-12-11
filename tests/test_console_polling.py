"""Exercise the log cache and the console's polling schedule without opening a browser."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT / "tools"))
import web_ui as ui  # noqa: E402


class LogTailTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.log = root / "run_sample.log"
        self.console = root / "console.log"
        self.log.write_bytes(b"start\n")
        self.console.write_bytes(b"check config\n")
        changes = patch.multiple(ui, LOG_TAILS={}, CONSOLE_LOG=self.console)
        changes.start()
        self.addCleanup(changes.stop)

    def test_pollers_share_a_cache_and_skip_unchanged_payloads(self):
        with patch.object(ui, "tail_text", wraps=ui.tail_text) as read_tail:
            with ThreadPoolExecutor(max_workers=4) as callers:
                results = list(callers.map(lambda n: ui.cached_tail_text(self.log, n),
                                           (120, 260, 120, 240)))
            self.assertEqual(results, [["start\n"]] * 4)
            read_tail.assert_called_once_with(self.log, 260)

            first = ui.logs_payload(self.log, 260, "")
            self.assertEqual(first["console"], ["check config\n"])
            self.assertEqual(first["lines"], ["start\n"])
            unchanged = ui.logs_payload(self.log, 260, first["revision"])
            self.assertEqual(unchanged, {"revision": first["revision"], "unchanged": True})
            self.assertEqual(read_tail.call_count, 2)

            self.console.write_bytes(b"configuration error\n")
            changed = ui.logs_payload(self.log, 260, first["revision"])
            self.assertNotEqual(changed["revision"], first["revision"])
            self.assertEqual(changed["console"], ["configuration error\n"])
            self.assertEqual(read_tail.call_count, 3)

    def test_replacement_invalidates_the_tail_with_same_size_and_mtime(self):
        self.assertEqual(ui.cached_tail_text(self.log, 120), ["start\n"])
        original = self.log.stat()
        replacement = self.log.with_suffix(".tmp")
        replacement.write_bytes(b"other\n")
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        replacement.replace(self.log)
        self.assertEqual(ui.cached_tail_text(self.log, 120), ["other\n"])
        self.log.unlink()
        self.assertEqual(ui.cached_tail_text(self.log, 120), [])

    def test_read_during_write_is_retried_on_next_poll(self):
        raw_tail = ui.tail_text

        def tail_during_append(path, n):
            lines = raw_tail(path, n)
            if path == self.log:
                path.write_bytes(b"start\nfinished\n")
            return lines

        with patch.object(ui, "tail_text", side_effect=tail_during_append):
            first = ui.logs_payload(self.log, 260, "")
        self.assertEqual(first["lines"], ["start\n"])
        self.assertEqual(first["revision"], "")
        self.assertEqual(ui.cached_tail_text(self.log, 120), ["start\n", "finished\n"])

    def test_empty_result_after_io_error_does_not_poison_cache(self):
        with patch.object(ui, "tail_text", side_effect=[[], ["start\n"]]):
            self.assertEqual(ui.cached_tail_text(self.log, 120), [])
            self.assertEqual(ui.cached_tail_text(self.log, 120), ["start\n"])

    def test_handler_revision_and_probe_activity(self):
        handler = object.__new__(ui.Handler)
        handler._check_host = Mock(return_value=True)
        handler._json = Mock()
        with patch.object(ui, "display_run_log", return_value=self.log), patch.object(ui, "touch") as touch:
            handler.path = "/api/ping"
            handler.do_GET()
            touch.assert_not_called()

            handler.path = "/api/logs?n=260"
            handler.do_GET()
            first = handler._json.call_args.args[0]
            self.assertEqual(first["lines"], ["start\n"])
            handler.path += "&after=" + first["revision"]
            handler.do_GET()
            self.assertTrue(handler._json.call_args.args[0]["unchanged"])
            self.assertEqual(touch.call_count, 2)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the console script test")
    def test_browser_polling_and_failed_task_output(self):
        result = subprocess.run(
            ["node", str(Path(__file__).with_name("console_polling_scenarios.js")),
             str(PROJECT / "tools" / "web_ui.html")],
            capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

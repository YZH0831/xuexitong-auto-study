"""仅供手动执行的本机浏览器回归。"""

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cxlab import answers, course, quiz, video
from cxlab.config import Config

LOG = logging.getLogger(__name__)


class BrowserTests(unittest.TestCase):
    def test_submit_status_in_real_browser(self):
        from playwright.sync_api import Error, sync_playwright

        html = """<button id="submitBtn">提交</button>
<script>
document.querySelector('button').onclick = async function() {
  await fetch('/submit/answer', {method: document.body.dataset.method});
  this.remove();
};
</script>"""
        with sync_playwright() as p:
            for channel in ("msedge", "chrome"):
                try:
                    browser = p.chromium.launch(channel=channel, headless=True)
                    break
                except Error:
                    continue
            else:
                self.skipTest("没有可用的本机 Edge/Chrome")
            try:
                course_page = browser.new_page()
                course_markup = """
                    <li class="courseItem"><a href="/visit/stucoursemiddle?courseid=1&clazzid=2&cpi=3">
                        <span class="courseName" title="完整课程名称">缩写...</span></a></li>
                    <li class="course" courseid="4" clazzid="5" personid="6">
                        <a href="/mycourse/studentcourse"><span class="course-name">常规课程</span></a></li>
                """
                reply = SimpleNamespace(ok=True, url=course.COURSES_URL, text=lambda: course_markup)
                request = SimpleNamespace(get=lambda *_a, **_kw: reply)
                session = SimpleNamespace(page=course_page, context=SimpleNamespace(request=request))
                with patch.object(course_page, "goto", side_effect=TimeoutError("test")):
                    cards = course.list_courses(session, Config({"login": {"nav_timeout_ms": 1000}}), LOG)
                self.assertEqual([(card["name"], card["cpi"]) for card in cards],
                                 [("完整课程名称", "3"), ("常规课程", "6")])
                self.assertTrue(cards[0]["url"].startswith("https://mooc1.chaoxing.com/visit/"))
                course_page.close()

                for method, code, expected in (("POST", 200, True), ("POST", 503, False), ("GET", 200, False)):
                    with self.subTest(method=method, code=code):
                        page = browser.new_page()

                        def respond(route):
                            if route.request.url.endswith("/submit/answer"):
                                route.fulfill(status=code, body="test response")
                            else:
                                route.fulfill(status=200, content_type="text/html",
                                              body=f'<body data-method="{method}">{html}</body>')

                        page.route("**/*", respond)
                        page.goto("http://127.0.0.1:43123/test")
                        page.wait_for_load_state("domcontentloaded")
                        self.assertEqual(quiz.submit_quiz(page, LOG), expected)
                        page.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()

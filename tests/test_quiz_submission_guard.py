"""本机 Edge 回归，核对漏答拦截、弹窗处理和模型补答。"""

import logging
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from playwright.sync_api import Error, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cxlab import quiz
from cxlab.config import Config, parse_config


LOG = logging.getLogger(__name__)
NATIVE_QUESTION = """
<fieldset data-question-id="1"><legend>哪一项是测试选项？</legend>
  <label><input type="radio" name="question-1">第一个答案</label>
  <label><input type="radio" name="question-1">第二个答案</label>
</fieldset>
"""


class QuizSubmissionGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        for channel in ("msedge", "chrome"):
            try:
                cls.browser = cls.playwright.chromium.launch(channel=channel, headless=True)
                cls.addClassCleanup(cls.browser.close)
                break
            except Error:
                continue
        else:
            raise unittest.SkipTest("没有可用的 Edge/Chrome")

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)

    def test_existing_popup_blocks_the_first_submit_click(self):
        self.page.set_content("""
            <button onclick="window.clicked=1">提交</button>
            <div role="dialog">还有 2 道题未作答，确定提交吗？
              <button id="popok" onclick="window.confirmed=1">确定</button>
            </div>
        """)
        self.assertFalse(quiz.submit_quiz(self.page, LOG))
        self.assertIsNone(self.page.evaluate("window.clicked"))
        self.assertIsNone(self.page.evaluate("window.confirmed"))

    def test_popup_after_click_is_not_confirmed(self):
        self.page.set_content("""
            <button onclick="document.querySelector('#warn').hidden=false">提交</button>
            <div id="warn" role="dialog" hidden>有题目没做完，请先完成答题
              <button id="popok" onclick="window.confirmed=1">确定</button>
            </div>
        """)
        with patch.object(quiz, "_wait"):
            self.assertFalse(quiz.submit_quiz(self.page, LOG))
        self.assertIsNone(self.page.evaluate("window.confirmed"))

    def test_native_incomplete_confirmation_is_dismissed(self):
        self.page.set_content("""
            <button onclick="window.confirmed=confirm('还有 1 道题未作答，确定交卷吗？')">提交</button>
        """)
        with patch.object(quiz, "_wait"):
            self.assertFalse(quiz.submit_quiz(self.page, LOG))
        self.assertIs(self.page.evaluate("window.confirmed"), False)

    def test_masked_unparsed_question_blocks_full_paper_submission(self):
        self.page.set_content(NATIVE_QUESTION + """
            <form><input type="radio" name="unknown">一个漏解析的选项</form>
            <button onclick="window.clicked=1">提交</button>
        """)
        cfg = Config({"quiz": {"on_unknown": "submit_blank", "llm": {"enabled": True},
                              "tiku": {"enabled": False}}})
        bank = Mock()
        model = Mock(enabled=True, model="测试模型")
        model.available.return_value = (True, "")
        model.solve.return_value = ("B", 0.95, "测试")
        with patch.object(quiz, "_wait"), patch.object(quiz, "LLMAnswer", return_value=model), \
                patch.object(quiz, "decode_font_texts"):
            state, reason = quiz.run_quiz(None, cfg, LOG, self.page, Mock(), bank)
        self.assertEqual(state, "failed")
        self.assertIn("未提交", reason)
        self.assertIsNone(self.page.evaluate("window.clicked"))

    def test_recovered_native_options_go_to_the_model_before_submission(self):
        self.page.set_content(NATIVE_QUESTION + "<button>提交</button>")
        cfg = Config({"quiz": {"on_unknown": "pause", "llm": {"enabled": True},
                              "tiku": {"enabled": False}}})
        model = Mock(enabled=True, model="测试模型")
        model.available.return_value = (True, "")
        model.solve.return_value = ("B", 0.95, "测试")
        with (
            patch.object(quiz, "_wait"),
            patch.object(quiz, "LLMAnswer", return_value=model),
            patch.object(quiz, "decode_font_texts"),
            patch.object(quiz, "read_result", return_value=100),
            patch.object(quiz, "submit_quiz", side_effect=lambda *a, ready=None: ready()) as submit,
        ):
            state, reason = quiz.run_quiz(None, cfg, LOG, self.page, Mock(), Mock())
        model.solve.assert_called_once()
        submit.assert_called_once()
        self.assertEqual(state, "done")
        self.assertIn("100", reason)
        self.assertTrue(self.page.get_by_role("radio", name="第二个答案").is_checked())

    def test_legacy_allow_blank_is_migrated_to_skip(self):
        for mode in ("pause", "submit_blank"):
            self.assertEqual(parse_config(f"quiz: {{on_unknown: {mode}}}").quiz.on_unknown, "skip")

    def test_rejected_model_candidate_keeps_submit_button_untouched(self):
        self.page.set_content(NATIVE_QUESTION + '<button onclick="window.clicked=1">提交</button>')
        cfg = Config({"quiz": {"llm": {"enabled": True}, "tiku": {"enabled": False}}})
        model = Mock(enabled=True, model="测试模型")
        model.available.return_value = (True, "")
        model.solve.side_effect = [("C", 0.98, "无对应选项"), (None, 0.0, "无法核实")]
        with (
            patch.object(quiz, "_wait"),
            patch.object(quiz, "LLMAnswer", return_value=model),
            patch.object(quiz, "decode_font_texts"),
        ):
            state, reason = quiz.run_quiz(None, cfg, LOG, self.page, Mock(), Mock())
        self.assertEqual(model.solve.call_count, 2)
        self.assertEqual(state, "failed")
        self.assertIn("本轮未提交", reason)
        self.assertIsNone(self.page.evaluate("window.clicked"))


if __name__ == "__main__":
    unittest.main()

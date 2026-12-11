"""切章后仍有旧内容，以及提交状态不明时的离线回归。"""

import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cxlab import course, quiz, runner, video


HOST = "https://mooc1.chaoxing.com"
OLD = "120"
TARGET = "121"
LOG = logging.getLogger(__name__)


def study_url(cid):
    return f"{HOST}/mooc-ans/mycourse/studentstudy?chapterId={cid}"


def cards_frame(cid):
    return SimpleNamespace(url=f"{HOST}/mooc-ans/knowledge/cards?knowledgeid={cid}", child_frames=[])


class ChapterNavigationTests(unittest.TestCase):
    def setUp(self):
        self.runner = runner.Runner.__new__(runner.Runner)
        self.runner.log = LOG
        self.runner.report = Mock()
        self.runner.session = Mock()
        self.runner.popup = Mock()
        self.runner.failed_this_run = []
        self.runner.failed_chapters = []
        self.runner._chapter_locked = Mock(return_value=False)
        self.chapter = course.Chapter(TARGET, "下一知识点", None, 1)
        self.old_cards = cards_frame(OLD)
        self.page = SimpleNamespace(url=study_url(OLD), frames=[self.old_cards], wait_for_timeout=Mock())
        self.page.goto = Mock()
        self.runner._tree_page = Mock(return_value=self.page)
        self.runner.session.click_capture.return_value = (self.page, False)
        self.nav_frame = SimpleNamespace(url=study_url(OLD))
        self.element = Mock()

    def test_waiting_on_previous_chapter_reopens_only_exact_target(self):
        new_cards = cards_frame(TARGET)
        self.element.get_attribute.return_value = study_url(TARGET)

        def change_page(url, **kwargs):
            self.page.url = url
            self.page.frames.append(new_cards)

        self.page.goto.side_effect = change_page
        with patch.object(course, "chapter_element", return_value=(self.nav_frame, self.element)):
            page, cards = self.runner._open_chapter(self.chapter)
        self.assertIs(page, self.page)
        self.assertIs(cards, new_cards)
        self.page.goto.assert_called_once_with(study_url(TARGET), wait_until="commit", timeout=12000)

    def test_stale_chapter_is_recorded_manual_without_playing_old_content(self):
        self.element.get_attribute.return_value = study_url("1210")
        with patch.object(course, "chapter_element", return_value=(self.nav_frame, self.element)), \
                patch.object(runner.video_mod, "play_video") as play, \
                patch.object(self.runner, "_try_open_quiz") as open_quiz:
            self.assertEqual(self.runner.process_chapter(self.chapter), "manual")
        self.page.goto.assert_not_called()
        play.assert_not_called()
        open_quiz.assert_not_called()
        self.assertIn(self.chapter, self.runner.failed_chapters)
        self.assertEqual(self.runner.report.add.call_args.args[1:3], ("章节切换", "manual"))

    def test_working_page_never_reuses_the_chapter_tree_of_another_tab(self):
        old_tab = Mock()
        new_tab = Mock()
        page = SimpleNamespace(frames=[new_tab])
        with patch.dict(course._FRAME_CACHE, frame=old_tab):
            self.assertIs(course.find_chapters_frame(page), new_tab)
        old_tab.query_selector.assert_not_called()

    def test_verified_video_frame_excludes_the_previous_player(self):
        target_cards = cards_frame(TARGET)
        player = SimpleNamespace(child_frames=[])
        target_cards.child_frames.append(player)
        self.page.frames += [target_cards, player]
        self.runner._should_handle = Mock(return_value=True)
        self.runner._handle_live = Mock(return_value=None)
        self.runner.humanizer = Mock()
        self.runner.cfg = Mock()
        self.runner.task_count = 0
        with patch.object(runner.video_mod, "play_video", return_value=("done", "ok")) as play:
            self.assertEqual(self.runner._play_video_here(self.page, self.chapter), ("done", "ok"))
        scoped_page = play.call_args.args[3]
        self.assertEqual(len(scoped_page.frames), 2)
        self.assertIs(scoped_page.frames[0], target_cards)
        self.assertIs(scoped_page.frames[1], player)

    def test_advance_never_clicks_submit(self):
        submit = Mock()
        self.runner._advance_candidates = Mock(return_value=[("提交", submit)])
        self.runner._page_state = Mock(return_value=())
        self.runner.session.context.pages = []
        self.assertFalse(self.runner._click_next_block(self.page))
        submit.click.assert_not_called()
        submit.evaluate.assert_not_called()

    def test_submit_without_confirmation_does_not_repeat(self):
        page = Mock(url=study_url(TARGET), page=None)
        button = Mock()
        with patch.object(quiz, "_submit_button", return_value=button), \
                patch.object(quiz, "_wait"), \
                patch.object(quiz, "_confirm_dialog", return_value=True) as confirm, \
                patch.object(quiz, "_unanswered_hint", return_value=""):
            self.assertFalse(quiz.submit_quiz(page, LOG))
        button.click.assert_called_once()
        confirm.assert_called_once()
        self.assertEqual(page.remove_listener.call_count, 2)

    def test_wrong_video_answer_has_its_own_manual_outcome(self):
        overlay = Mock()
        overlay.is_visible.return_value = True
        self.old_cards.query_selector = Mock(return_value=None)
        with patch.object(video, "_query_one", return_value=(overlay, "test")), \
                patch.object(video, "solve_video_quiz", return_value=(False, video.POPUP_WRONG_NOTE)):
            self.assertEqual(video.tick_video_overlays(self.page, LOG, quiz_solver=Mock()), "quiz_wrong")


if __name__ == "__main__":
    unittest.main()

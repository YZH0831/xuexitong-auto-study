"""课程进度、答题和题库的离线故障回归。"""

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
OPTIONS = [
    {"letter": "A", "text": "切断电源"},
    {"letter": "B", "text": "疏散人员"},
    {"letter": "C", "text": "盲目操作"},
    {"letter": "D", "text": "返回现场"},
]


class StudyReliabilityTests(unittest.TestCase):
    def test_partial_multiple_and_ambiguous_single_are_not_clicked(self):
        multi = quiz.Question("应怎样处置", "multi", OPTIONS, None)
        single = quiz.Question("应怎样处置", "single", OPTIONS, None)
        with patch.object(quiz, "_click_option", return_value=True) as click:
            self.assertFalse(quiz.fill_answer(multi, "切断电源、疏散人员、未知选项", LOG))
            self.assertFalse(quiz.fill_answer(single, "AB", LOG))
            self.assertFalse(quiz.fill_answer(single, "Cooling", LOG))
            click.assert_not_called()
        self.assertIsNone(quiz._tiku_text_to_letters("切断电源#疏散人员#未知", OPTIONS, "multi"))
        self.assertEqual(quiz._tiku_text_to_letters("切断电源#疏散人员", OPTIONS, "multi"), "AB")
        with patch.object(quiz, "_click_option", return_value=True) as click, \
                patch.object(quiz, "_read_recorded_answer", return_value=None):
            self.assertTrue(quiz.fill_answer(multi, "切断电源|疏散人员", LOG))
            self.assertEqual([call.args[0]["letter"] for call in click.call_args_list], ["A", "B"])

    def test_bad_bank_items_do_not_break_loading_or_undo_new_answers(self):
        with tempfile.TemporaryDirectory() as temp:
            official = Path(temp) / "answers.json"
            pool = Path(temp) / "pool.json"
            official.write_text(json.dumps({"questions": [
                None, "破损记录", {"stem": "有效题", "answer": "C", "source": []},
                {"stem": "坏答案", "answer": {}},
            ]}), encoding="utf-8")
            bank = answers.QuestionBank(official, pool, LOG)
            self.assertEqual(bank.lookup("有效题")["answer"], "C")
            self.assertIsNone(bank.lookup("坏答案"))
            long_stem = "本题题干有很长的描述" * 38 + "具体问题"
            with patch.object(answers.time, "strftime", return_value="2026-12-11 12:00:00"):
                bank.record(long_stem, "A", "single")
                bank.save_pool()
                bank.record(long_stem, "B", "single")
                self.assertFalse(bank.forget(long_stem))
                bank.save_pool()
            self.assertEqual(answers.QuestionBank(official, pool, LOG).lookup(long_stem)["answer"], "B")
            other = long_stem + "另一个题干"
            bank.record(other, "D", source="online")
            bank.save_pool()
            self.assertTrue(bank.forget(other))
            bank.save_pool()
            self.assertNotIn(other, [item["stem"] for item in json.loads(pool.read_text(encoding="utf-8"))])

    def test_invalid_progress_does_not_mark_courses_complete(self):
        data = {
            "1": {"message": "数据暂不可用"},
            "2": {"totalcount": 2, "finishcount": 2},
            "3": {"totalcount": "bad", "unfinishcount": 0},
            "4": {"totalcount": 2, "finishcount": 1, "unfinishcount": 0},
            "5": {"totalcount": "0", "unfinishcount": "0"},
            "6": {"totalcount": "4", "unfinishcount": "2"},
            "7": {"totalcount": 1, "finishcount": 1},
        }
        response = SimpleNamespace(ok=True, json=lambda: data)
        request = SimpleNamespace(post=lambda *_a, **_kw: response)
        session = SimpleNamespace(context=SimpleNamespace(request=request))
        info = SimpleNamespace(course_id="a", clazzid="b", cpi="c", userid="d")
        expected = {
            "2": {"total": 2, "finish": 2, "unfinish": 0},
            "5": {"total": 0, "finish": 0, "unfinish": 0},
            "6": {"total": 4, "finish": 2, "unfinish": 2},
        }
        self.assertEqual(course.chapter_status(session, info, ["1", "2", "3", "4", "5", "6"], LOG), expected)
        response.ok = False
        self.assertEqual(course.chapter_status(session, info, ["2"], LOG), {})

    def play_with_fake_clock(self, evaluate, *, real_watch=False):
        clock = [0.0]
        config = Config({"video": {"speed": 1.0, "duration_required_1x": True,
                                   "answer_popup_quiz": False, "timeout_per_video_min": 0.05,
                                   "poll_interval_s": 1}})
        frame = SimpleNamespace(url="local")
        media = SimpleNamespace(evaluate=lambda script, *_args: evaluate(script, clock[0]))
        page = SimpleNamespace(evaluate=lambda _script: {"hidden": False}, wait_for_timeout=lambda _ms: None)
        session = SimpleNamespace(keep_alive=lambda: None)
        popup = SimpleNamespace(tick=lambda _page: None)

        def advance(seconds):
            clock[0] += seconds

        with patch.object(video.time, "monotonic", lambda: clock[0]), \
                patch.object(video.time, "sleep", advance), \
                patch.object(video, "find_player_frame", return_value=frame), \
                patch.object(video, "prepare_player"), \
                patch.object(video, "find_video_element", return_value=(frame, media)) as find, \
                patch.object(video, "detect_rules", return_value=(None, False)), \
                patch.object(video, "detect_completion_ratio", return_value=None), \
                patch.object(video, "_kick"):
            result = video.play_video(session, config, LOG, page, popup, None,
                                      require_real_watch=real_watch)
        return result, clock[0], find.call_count

    def test_recreating_a_detached_player_respects_the_deadline(self):
        def detached(_script, _seconds):
            raise RuntimeError("element detached")

        (status, note), elapsed, finds = self.play_with_fake_clock(detached)
        self.assertEqual(status, "failed")
        self.assertIn("播放超时", note)
        self.assertLessEqual(elapsed, 3.01)
        self.assertGreater(finds, 1)

    def test_buffering_does_not_count_as_real_watch_time(self):
        def buffering(_script, _seconds):
            return {"ct": 0.2, "dur": 1.0, "paused": False, "ended": False, "rate": 1.0}

        (status, note), _, _ = self.play_with_fake_clock(buffering, real_watch=True)
        self.assertEqual(status, "failed")
        self.assertIn("播放超时", note)

    def test_advancing_visible_one_speed_video_counts_as_real_watch_time(self):
        def advancing(_script, seconds):
            return {"ct": min(seconds, 2), "dur": 2.0, "paused": seconds >= 2,
                    "ended": seconds >= 2, "rate": 1.0}

        (status, _), elapsed, _ = self.play_with_fake_clock(advancing, real_watch=True)
        self.assertEqual(status, "done")
        self.assertEqual(elapsed, 2)


if __name__ == "__main__":
    unittest.main()

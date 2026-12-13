# -*- coding: utf-8 -*-
"""主流程编排：登录 -> 定位课程 -> 逐章节推进 -> 任务点处理 -> 作业 -> 输出报告。"""
import re
import time
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

from . import course as course_mod
from . import document as document_mod
from . import homework as homework_mod
from . import local_repair as local_repair_mod
from . import login as login_mod
from . import quiz as quiz_mod
from . import video as video_mod
from .answers import QuestionBank
from .browser import BrowserSession
from .humanize import Humanizer
from .logutil import mask_text
from .online_answer import OnlineAnswer
from .popups import PopupGuard, RiskControlStop
from .report import Report

TYPE_LABEL = {
    "video": "视频",
    "document": "文档/课件",
    "read": "阅读",
    "quiz": "章节测验",
    "live": "直播",
    "unknown": "未知",
}

ROOT = Path(__file__).resolve().parent.parent

# 浏览器/页面被关闭的特征：用户关了窗口、浏览器崩溃等。
# 这种状态下继续跑只会对每个章节反复报错，必须立刻停而不是硬撑完 65 个章节。
_BROWSER_GONE_MARKERS = (
    "Target page, context or browser has been closed",
    "Browser has been closed",
    "Target closed",
    "Connection closed",
)


def _is_browser_gone(exc):
    """判断异常是否「浏览器已被关闭」而非普通业务错误。"""
    if type(exc).__name__ in ("TargetClosedError", "BrowserClosedError"):
        return True
    msg = str(exc)
    return any(k in msg for k in _BROWSER_GONE_MARKERS)


class _ChapterReview(NamedTuple):
    status: str
    note: str
    unconfirmed: bool = False


def _review_chapter(status: str, note: str, hint: int | None) -> _ChapterReview:
    """只解释复核证据。未知结果沿用 manual 事件，由运行器另记 unknown 汇总。"""
    if hint == course_mod.LOCKED_HINT:
        return _ChapterReview("skipped", note + "；小圆显示未开放，按规则跳过")
    if hint == 0:
        return _ChapterReview("done" if status == "failed" else status, note + "；复核：平台已标记完成")
    if hint == -1:
        return _ChapterReview("skipped" if status == "done" else status,
                              note + "；复核：平台显示橙色 0（无未完成任务点）")
    if hint is not None:
        return _ChapterReview("failed" if status == "done" else status,
                              note + f"；复核：平台仍显示 {hint} 个未完成")
    if status == "done":
        return _ChapterReview("manual", note + "；平台结果未确认，本轮不重复处理", unconfirmed=True)
    return _ChapterReview(status, note)


class _ChapterNavigationError(RuntimeError):
    """内容仍指向别的章节，当前操作应停止。"""


class _FrameScope:
    """把播放器限制到单个任务卡 iframe，但鼠标/弹窗/页面属性仍走真实 page。"""

    def __init__(self, page, frame, frames=None):
        self._page = page
        self.frames = frames if frames is not None else [frame]
        self.main_frame = frame

    def __getattr__(self, name):
        return getattr(self._page, name)


class Runner:
    def __init__(self, cfg, log, args):
        self.cfg = cfg
        self.log = log
        self.args = args
        self.session = None
        self.popup = None
        self.report = None
        self.bank = None
        self.course = None
        self.humanizer = None
        self.online = None
        self.task_count = 0
        self.start_ts = 0.0
        self.stop_reason = ""
        self.exit_code = 0
        # 平台进度（以接口为准，供日志与报告对照）
        self.platform_done = 0
        self.platform_total = 0
        self._course_index = 0
        self._chapter_results = {}
        self._unconfirmed: set[str] = set()
        self._cancelled = False
        self.done_this_run = []
        self.skipped_this_run = []      # 本次新完成的知识点标题
        self.failed_this_run = []    # 本次失败/需人工的标题
        self.failed_chapters = []    # 失败重试队列（本章节对象）
        self._chapters_cache = []
        self._submit_blocked_ids = set()  # 提交被平台拦截的章节：本 run 不再自动重提
        self._popup_wrong_ids = set()
        self._local_repair_attempted = set()  # 本 run 已唤起过本地助手的章节
        self._last_chapter_note = ""
        # 会话健康 / 掉线自愈
        self._last_probe = 0.0
        self._relogin_times = []
        self.relogin_count = 0
        self.relogin_failed = 0
        self.net_wait_count = 0
        self._mt_recover_total = 0      # 本轮「多终端登录」自动重连累计次数
        # 课时选择状态
        self.lesson_mode = "all"        # all | index | per_course
        self.lesson_rule = ""           # index 模式下的表达式
        self.interactive = False
        self.plan = []                  # [(课程名, 课时数或None, 规则说明)]

    # ---------------- 入口 ----------------
    def run(self):
        log = self.log
        try:
            result = self._execute()
        finally:
            # 先记录统计，独立保存与关闭。保留原始非零退出码及取消时的 None。
            self._finish_step("运行统计", self._summarize)
            if self.bank is not None:
                self._finish_step("保存题库", self.bank.save_pool)
            if self.online is not None:
                self._finish_step("关闭查询服务", self.online.close)
            if self.session is not None:
                self._finish_step("关闭浏览器", self.session.close)
            if self.report is not None:
                self.report.outcome = self._outcome()
                self.report.exit_code = self.exit_code
                self.report.chapter_results = list(self._chapter_results.values())
                self._finish_step("写入报告", self.report.write)
            log.info("运行结束 exit_code=%s outcome=%s", self.exit_code, self._outcome())
        return self.exit_code or result

    def _outcome(self) -> str:
        if self.exit_code:
            return {2: "safety_stop", 130: "interrupted"}.get(self.exit_code, "failed")
        if self._cancelled:
            return "cancelled"
        if self.stop_reason:
            return "stopped"
        if getattr(self.args, "dry_run", False) or getattr(self.args, "list_courses", False):
            return "preview"
        if self.report and any(r["status"] in ("manual", "failed") for r in self.report.rows):
            return "review"
        return "finished"  # 进程结束，不能据此推断课程全部完成。

    def _finish_step(self, label, action):
        try:
            action()
        except (Exception, KeyboardInterrupt) as exc:
            self.exit_code = self.exit_code or (130 if isinstance(exc, KeyboardInterrupt) else 1)
            self.log.error("收尾失败 [%s] %s", label, type(exc).__name__)

    def _execute(self):
        cfg, log = self.cfg, self.log
        try:
            self.session = BrowserSession(cfg, log)
            self.popup = PopupGuard(cfg, log)
            self.bank = QuestionBank(cfg.quiz.answers_file, cfg.quiz.pool_file, log)
            self.report = Report(cfg.output_dir, cfg.course.name_contains or cfg.course.url, log)
            self.humanizer = Humanizer(cfg, log)
            self.session.humanizer = self.humanizer
            self.online = OnlineAnswer(cfg, log)
            # 视频弹题复用同一个搜题实例（共享额度/节流/冷却），避免每个视频重置上限
            self.session.online = self.online
            # 视频弹题也接本地题库：查库优先，答对后沉淀，下次同一题不再烧额度
            self.session.bank = self.bank
            self.start_ts = time.time()
            log.info(
                f"拟人化操作: {'开启' if self.humanizer.enabled else '关闭'} | "
                f"联网搜题: {'开启' if self.online.enabled else '关闭'}"
                f"（上限 {self.online.max_searches or '∞'} 次，间隔 {self.online.min_interval:.0f}s）"
            )

            if not login_mod.ensure_login(self.session, cfg, log):
                self.report.add("登录", "账号登录", "failed", "登录失败或超时，请检查账号/网络后重试")
                self.exit_code = 1
                return self.exit_code
            log.info(f"题库条目数: {self.bank.size}")
            if getattr(self.args, "list_courses", False):
                cards = course_mod.list_courses(self.session, cfg, log)
                course_mod.annotate_courses(self.session, cfg, log, cards)
                print("\n===== 你的课程列表（含状态判定）=====")
                for i, c in enumerate(cards, 1):
                    st = course_mod.STATUS_LABELS.get(c.get("status", "unknown"), "")
                    print(f"  [{course_mod.label_for(i):>2}] {c['name']}  [{st}] {c.get('status_reason', '')}")
                    print(f"        courseId={c['course_id']}")
                if not cards:
                    print("  （未读到课程，请检查登录态）")
                print("\n提示：可用 --select \"课程名或ID,逗号分隔\" 指定要跑的课程；--pick 交互勾选。")
                return
            courses = course_mod.choose_courses(self.session, cfg, log, getattr(self.args, "select", ""))
            statuses = cfg.get("_course_status") or []
            if statuses:
                counts: dict[str, int] = {}
                for _, st, _ in statuses:
                    counts[st] = counts.get(st, 0) + 1
                summary = "、".join(f"{course_mod.STATUS_LABELS.get(k, k)} {v} 门"
                                    for k, v in counts.items())
                log.info(f"课程状态判定汇总：{summary}")
                self.report.add("全局", "课程状态判定", "skipped", summary)
            dropped = cfg.get("_course_dropped") or []
            if dropped:
                self.report.add(
                    "全局", "已排除课程（不再处理）", "skipped",
                    "；".join(f"{n}（{course_mod.STATUS_LABELS.get(s, s)}）" for n, s, _ in dropped),
                )

            self.lesson_mode = str(cfg.course.lesson_selection.mode or "all").lower()
            self.lesson_rule = str(cfg.course.lesson_selection.indexes or "")
            self.interactive = bool(cfg.course.pick_interactively) or self.lesson_mode == "pick"

            # 交互选择：课程（字母多选）→ 课时范围 → 确认执行
            if self.interactive:
                self._ask_lesson_strategy(courses)
                if not self._confirm_plan(courses):
                    self._cancelled = True
                    log.warning("用户取消执行，未做任何学习动作")
                    self.report.add("全局", "执行计划", "skipped", "用户在选择阶段取消")
                    return
            elif bool(cfg.safety.confirm_before_run):
                if not self._confirm_plan(courses):
                    self._cancelled = True
                    log.warning("用户取消执行")
                    self.report.add("全局", "执行计划", "skipped", "用户取消")
                    return

            multi = len(courses) > 1
            if multi:
                self.report.course_name = f"{len(courses)} 门课程"
            log.info(f"本次将处理 {len(courses)} 门课程")

            for idx, course in enumerate(courses, 1):
                self._course_index = idx
                self.failed_chapters = []
                self._chapters_cache = []
                self.platform_done = self.platform_total = 0
                self._unconfirmed.clear()
                self.report.set_course(course.name if multi else "")
                log.info("=" * 60)
                log.info(f"课程 {idx}/{len(courses)}: {course.name}")
                log.info("=" * 60)
                try:
                    self.course = course_mod.enter_course(self.session, course, cfg, log)
                    self.process_one_course()
                    if self.stop_reason:
                        break
                except RiskControlStop as exc:
                    self.stop_reason = str(exc)
                    self.exit_code = 2
                    log.error(f"触发风控保护，停止后续课程：{exc}")
                    self.report.add(course.name, "风控中止", "manual", str(exc)[:100])
                    break
                except Exception as exc:  # noqa: BLE001
                    self.exit_code = 1
                    if _is_browser_gone(exc):
                        self.stop_reason = "浏览器被关闭"
                        log.error(f"课程 [{course.name}] 中途浏览器被关闭 → 停止后续课程")
                        self.report.add(course.name, "课程整体", "failed", "浏览器被关闭")
                        break
                    log.exception(f"课程 [{course.name}] 处理异常: {exc}")
                    self.report.add(course.name, "课程整体", "failed", str(exc)[:120])
                # 停止或中断时，由 run 的独立收尾路径保存，避免覆盖原始异常。
                self.bank.save_pool()
                if idx < len(courses):
                    # 回到学习空间，准备下一门课程
                    try:
                        self.session.page.goto(course_mod.HOME_URL, wait_until="domcontentloaded", timeout=60000)
                        self.session.page.wait_for_timeout(2000)
                    except Exception:  # noqa: BLE001
                        pass
        except SystemExit as exc:
            # Preserve the CLI's original startup diagnostic and its real exit status.
            self.exit_code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
            raise
        except KeyboardInterrupt:
            self.exit_code = 130
            log.warning("用户中断运行")
        except RiskControlStop as exc:
            self.exit_code = 2
            self.stop_reason = str(exc)
            log.error(f"触发风控保护，已停止：{exc}")
            if self.report is not None:
                self.report.add("全局", "风控中止", "manual", str(exc)[:120])
        except Exception as exc:  # noqa: BLE001
            self.exit_code = 1
            log.exception(f"运行异常: {exc}")
            if self.report is not None:
                self.report.add("全局", "运行异常", "failed", str(exc)[:120])
        return self.exit_code

    def _summarize(self):
        log = self.log
        if self.report is not None and self.online is not None:
            st = self.online.stats()
            self.report.add(
                "全局",
                "本次运行概况",
                "skipped",
                f"处理任务点 {self.task_count} 个；联网搜题 {st['searches']} 次（命中 {st['hits']}）；"
                f"风控告警 {self.popup.risk_events if self.popup else 0} 次"
                + (f"；停止原因：{self.stop_reason}" if self.stop_reason else "")
                + (f"；断网等待 {self.net_wait_count} 次" if self.net_wait_count else "")
                + (f"；自动重登录 {self.relogin_count} 次"
                   if (self.relogin_count or self.relogin_failed) else "")
                + (f"（失败 {self.relogin_failed} 次）" if self.relogin_failed else ""),
            )
        # 本次结果 vs 平台进度（避免把"处理过"误读成"已完成"）
        if self.done_this_run or self.failed_this_run:
            log.info("=" * 62)
            log.info("本次结果对照（以平台登记为准，等同手机端所见）")
            log.info(f"  ✔ 平台已登记完成 {len(self.done_this_run)} 个"
                     + ("：" + "、".join(t[:22] for t in self.done_this_run[:8]) if self.done_this_run else ""))
            log.info(f"  ✘ 未完成/需人工 {len(self.failed_this_run)} 个"
                     + ("：" + "、".join(t[:22] for t in self.failed_this_run[:8]) if self.failed_this_run else ""))
            if self.platform_total:
                log.info(f"  平台当前进度：{self.platform_done}/{self.platform_total}"
                         "（手机端显示的就是这个数字）")
            log.info("  说明：日志中的「列表第 N/M 个」是章节序号，不代表已完成数量")
            log.info("=" * 62)

    # ---------------- 单门课程 ----------------
    def process_one_course(self):
        scope = self.cfg.course.scope
        if scope in ("chapters", "both"):
            self.process_chapters()
            if self.stop_reason:
                return
        if getattr(self.args, "dry_run", False):
            if scope in ("task_center", "both"):
                note = "试运行仅预览结构，不进入任务中心或执行任务"
                self.log.info(note)
                if self.report is not None:
                    self.report.add("任务中心", "试运行", "skipped", note)
            return
        if scope in ("task_center", "both"):
            self.process_task_center()
        if scope in ("chapters", "both"):
            # 章节处理可能把 session.page 停在章节详情页，作业入口只在课程主页
            # 的框架里。先回到课程主页再找作业，否则会误报"未找到作业 tab"。
            try:
                url = getattr(self.course, "url", "") or ""
                if url and self.session is not None and self.session.page is not None:
                    self.session.page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    self.session.page.wait_for_timeout(1500)
                    self.log.info("  已复位到课程主页，开始定位作业入口")
            except Exception as exc:  # noqa: BLE001
                self.log.debug(f"  复位课程主页失败（继续尝试定位作业）: {str(exc)[:80]}")
            homework_mod.run_homework(self.session, self.cfg, self.log, self.popup,
                                      self.report, self.course)

    # ---------------- 平台进度（权威口径） ----------------
    @staticmethod
    def _task_counts(status_map):
        """汇总接口的任务点数量，而不是把每个知识点误算成一个任务点。"""
        done = total = 0
        for value in status_map.values():
            count = int(value.get("total", 0) or 0)
            unfinished = int(value.get("unfinish", 0) or 0)
            finished = int(value.get("finish", max(0, count - unfinished)) or 0)
            total += count
            done += max(0, min(count, finished))
        return done, total

    def _refresh_platform_progress(self, chapters, quiet=False):
        """用接口刷新"平台已完成/总任务点"，这是手机端与网页端显示的一致口径。"""
        try:
            st = course_mod.chapter_status(self.session, self.course, [c.id for c in chapters], self.log)
        except Exception:  # noqa: BLE001
            st = {}
        if not st:
            return
        done, total = self._task_counts(st)
        self.platform_done, self.platform_total = done, total
        for c in chapters:
            v = st.get(c.id)
            if v:
                c.hint = (int(v.get("unfinish", 1) or 0) if int(v.get("total", 0) or 0) > 0
                          else (-1 if int(v.get("unfinish", 0) or 0) == 0 else 1))
        if not quiet:
            self.log.info(f"  平台进度：已完成任务点 {done}/{total}（与手机端显示一致）")

    # ---------------- 会话健康 / 掉线自愈 ----------------
    def _ensure_session(self, context=""):
        """定期探测会话状态：掉线→自动重登录；断网→等待恢复。返回 True 表示可继续。

        单端登录限制下，手机端登录会把电脑端顶下线，这里负责自愈。
        """
        cfg, log = self.cfg, self.log
        # 平台弹过「多终端登录」提示：这条只是"有设备登录"的通知，本程序自身重新登录
        # 同样会触发（其浏览器也是谷歌内核）。因此先做一次权威会话探测再下结论，
        # 不再一见提示就等 60 秒 / 重登（那既浪费时间，又因二次登录反过来制造真顶号）。
        if getattr(self.session, "multi_terminal_alert", False):
            return self._verify_multi_terminal(context)
        if not bool(cfg.login.auto_relogin):
            return True
        now = time.time()
        if now - self._last_probe < float(cfg.login.check_interval_s or 60):
            return True
        self._last_probe = now
        try:
            state = self.session.probe_session()
        except Exception as exc:  # noqa: BLE001
            log.debug(f"[会话] 探测异常（忽略）: {str(exc)[:60]}")
            return True
        tag = f"（{context}）" if context else ""
        if state == "ok":
            return True
        if state == "offline":
            log.warning(f"[会话] 网络不通{tag} → 等待网络恢复…")
            return self._wait_network(context)
        if state == "logged_out":
            log.warning(f"[会话] 电脑端已掉线{tag}（多见于手机端登录顶下线）")
            return self._do_relogin(context)
        log.debug(f"[会话] 探测结果未知{tag}，继续执行")
        return True

    def _verify_multi_terminal(self, context=""):
        """收到「多终端登录」提示后，用一次权威探测判定到底有没有被顶号。

        平台的这条 alert 只是"有设备登入"的通知，并不代表本会话已失效：
        - 本程序自身重新登录（浏览器同为谷歌内核）就会触发它；
        - 手机端登录把电脑顶下线时，会话才会真的失效。
        因此以 probe_session 的结果为准，给出明确结论，避免"分不清"：
          ok        → 未被顶号（多为自身登录/他人登录但会话仍有效），清标记继续跑，不重登、不空等
          logged_out→ 确实被顶号 → 走自动重新登录
          offline   → 网络问题，与顶号无关 → 走断网退避
        """
        cfg, log = self.cfg, self.log
        tag = f"（{context}）" if context else ""
        detail = getattr(self.session, "multi_terminal_detail", "") or ""
        # 先把标记消费掉；后续若探测到真掉线，_do_relogin 会自行处理会话。
        self.session.multi_terminal_alert = False
        self.session.multi_terminal_kicked = False
        try:
            state = self.session.probe_session()
        except Exception as exc:  # noqa: BLE001
            log.debug(f"[顶号判定] 探测异常（按掉线处理）: {str(exc)[:70]}")
            state = "logged_out"

        if state == "ok":
            self.session.multi_terminal_kicked = False
            log.info(f"[顶号判定] 结论=未被顶号{tag}"
                     + (f"（平台提示：{detail}）" if detail else "")
                     + "；本机会话探测正常 → 继续任务，不重登、不空等")
            self._last_probe = time.time()
            return True
        if state == "offline":
            log.warning(f"[顶号判定] 网络暂不可达{tag}，与顶号无关 → 等待网络恢复")
            return self._wait_network(context)
        # logged_out / unknown → 按真掉线处理
        self.session.multi_terminal_kicked = True
        log.warning(f"[顶号判定] 结论=确实被顶号{tag}"
                    + (f"（平台提示：{detail}）" if detail else "")
                    + "；本机会话已失效 → 自动重新登录")
        ok = self._do_relogin(context)
        self._last_probe = time.time()
        return ok

    def _recover_multi_terminal(self, context=""):
        """平台弹出「多终端登录」提示：等待 60 秒后自动重连，然后继续本轮。

        旧行为是永久暂停本轮。现在改为：等待 → 探测 → 掉线则自动重登录 →
        重进课程页 → 清除告警；重连成功返回 True 让调用方继续本轮，
        累计失败达到上限才返回 False（此时上层才会暂停本轮）。
        """
        cfg, log = self.cfg, self.log
        _wait = getattr(cfg.login, "multi_terminal_reconnect_wait_s", 60)
        _retry = getattr(cfg.login, "multi_terminal_max_retry", 5)
        wait_s = 60.0 if _wait is None else float(_wait)
        max_retry = 5 if _retry is None else max(1, int(_retry))
        tag = f"（{context}）" if context else ""

        for _ in range(max_retry):
            if self._mt_recover_total >= max_retry:
                break
            self._mt_recover_total += 1
            log.warning(f"[会话] 检测到多终端登录提示{tag} → 第 "
                        f"{self._mt_recover_total}/{max_retry} 次自动重连："
                        f"先等待 {wait_s:.0f} 秒让另一端会话稳定")
            time.sleep(wait_s)
            self.session.multi_terminal_alert = False
            try:
                state = self.session.probe_session()
            except Exception as exc:  # noqa: BLE001
                log.debug(f"[会话] 重连探测异常（按掉线处理）: {str(exc)[:70]}")
                state = "logged_out"

            if state == "offline":
                if not self._wait_network(context):
                    continue
                try:
                    state = self.session.probe_session()
                except Exception:
                    state = "logged_out"

            if state == "logged_out":
                log.warning(f"[会话] 电脑端已被顶下线{tag} → 自动重新登录")
                if not self._do_relogin(context):
                    log.warning(f"[会话] 第 {self._mt_recover_total} 次重连失败，"
                                f"{wait_s:.0f} 秒后重试")
                    continue
            else:
                # 会话仍有效：只重建课程上下文，不无故重新登录顶号
                self._resume_context()

            self.session.multi_terminal_alert = False
            self._last_probe = time.time()
            log.info("[会话] 自动重连成功 → 继续本轮（已完成的进度不会重做）")
            return True

        log.error(f"[会话] 自动重连 {self._mt_recover_total} 次仍未恢复 → "
                  "暂停本轮，下次运行自动续跑")
        return False

    def _wait_network(self, context=""):
        """网络断开：按退避序列等待恢复（不算作登录失败）。"""
        self.net_wait_count += 1
        delays = list(self.cfg.login.net_retry_delays_s or [15, 30, 60, 120, 300])
        for i, delay in enumerate(delays, 1):
            self.log.info(f"  等待 {delay} 秒后重试（{i}/{len(delays)}）…")
            time.sleep(float(delay))
            state = self.session.probe_session()
            if state == "ok":
                self.log.info("  网络已恢复，继续任务")
                self._last_probe = time.time()
                return True
            if state == "logged_out":
                return self._do_relogin(context)
        self.log.error("  网络长时间未恢复 → 本轮暂停；平台侧进度已保存，下次运行会自动续跑")
        return False

    def _do_relogin(self, context=""):
        """自动重新登录（带频率限制与冷却，避免频繁登录触发风控）。"""
        cfg, log = self.cfg, self.log
        hour_ago = time.time() - 3600
        self._relogin_times = [t for t in self._relogin_times if t > hour_ago]
        limit = int(cfg.login.max_relogin_per_hour or 6)
        if len(self._relogin_times) >= limit:
            cooldown = int(cfg.login.relogin_cooldown_s or 600)
            log.error(f"[会话] 1 小时内已自动重登录 {limit} 次（疑似账号在别处频繁登录）"
                      f"→ 冷却 {cooldown} 秒，避免触发风控")
            time.sleep(cooldown)
            self._relogin_times = [t for t in self._relogin_times if t > time.time() - 3600]
        self._relogin_times.append(time.time())
        if not (cfg.account.phone and cfg.account.password):
            log.warning("[会话] 未配置账号密码，只能扫码重登录（需人工）；"
                        "想无人值守请在 config.yaml 填 account.phone / account.password")
        ok = login_mod.relogin(self.session, cfg, log)
        if ok:
            self.relogin_count += 1
            course_mod.reset_caches()
            self._resume_context()
            self._last_probe = time.time()
        else:
            self.relogin_failed += 1
            log.error("[会话] 自动重登录失败；请人工处理后重新运行（已完成进度不会丢失）")
        return ok

    def _resume_context(self):
        """重新登录后重建上下文：回到当前课程页，保证从中断处续跑。"""
        if not self.course:
            return
        try:
            self.log.info(f"重新进入课程以续跑：{self.course.name}")
            course_mod.enter_course(self.session, self.course, self.cfg, self.log)
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"重进课程失败（下一个知识点会自动重试）: {str(exc)[:70]}")

    # ---------------- 课时选择（交互） ----------------
    def _ask_lesson_strategy(self, courses):
        """选择课时范围：全部 / 同一规则 / 逐门指定。"""
        log, cfg = self.log, self.cfg
        if self.lesson_mode != "pick":
            return
        print("\n===== 课时范围选择（已选 %d 门课程）=====" % len(courses))
        print("  [1] 全部课时 —— 每门课程从头学到尾（已完成的会自动跳过）")
        print("  [2] 指定课时 —— 用同一套序号筛选所有已选课程（如 1-5,8 或 A,C）")
        print("  [3] 逐门指定 —— 进入每门课程后单独挑选课时")
        ans = course_mod.read_line(">>> 请输入 1/2/3 后回车（默认 1）: ", 180, log, "1").strip()
        if ans == "2":
            self.lesson_mode = "index"
            self.lesson_rule = course_mod.read_line(
                ">>> 输入课时序号（如 1,3,5-8 或 A,C；all=全部）: ", 180, log, "all")
            log.info(f"课时规则：所有课程统一使用「{self.lesson_rule}」")
        elif ans == "3":
            self.lesson_mode = "per_course"
            log.info("课时规则：逐门课程分别指定")
        else:
            self.lesson_mode = "all"
            log.info("课时规则：全部课时")

    def _confirm_plan(self, courses):
        """执行前确认：打印计划摘要并要求 Y/n。"""
        label = {
            "all": "全部课时（已完成的自动跳过）",
            "index": f"指定课时：{self.lesson_rule or '未指定'}",
            "per_course": "逐门课程分别指定",
        }.get(self.lesson_mode, self.lesson_mode)
        print("\n===== 执行计划确认 =====")
        for i, c in enumerate(courses, 1):
            print(f"  [{course_mod.label_for(i)}] {c.name}")
        print(f"  课程数量：{len(courses)} 门")
        print(f"  课时范围：{label}")
        print("  提示：视频类课时按平台规则需 1 倍速真实播放，整体耗时较长；中途可 Ctrl+C 停止。")
        ans = course_mod.read_line("确认开始？[Y/n]: ", 180, self.log, "y").strip().lower()
        ok = ans in ("", "y", "yes", "是", "1")
        print("  -> " + ("已确认，开始执行" if ok else "已取消"))
        return ok

    def _select_lessons(self, course, chapters):
        """按选择规则筛选本课程的课时；返回要处理的章节列表。"""
        cfg = self.cfg
        per = cfg.course.lesson_selection.get("per_course") or {}
        for key, spec in per.items():
            if course_mod.match_course({"name": course.name, "course_id": course.course_id}, key):
                return self._filter_lessons(chapters, spec, course, source="配置(per_course)")
        if self.lesson_mode == "index" and self.lesson_rule:
            return self._filter_lessons(chapters, self.lesson_rule, course, source="统一规则")
        if self.lesson_mode == "per_course":
            return self._ask_lessons_per_course(course, chapters)
        return chapters

    def _ask_lessons_per_course(self, course, chapters):
        print(f"\n===== 课程【{course.name}】共 {len(chapters)} 个课时 =====")
        course_mod.print_lesson_list(chapters)
        print("\n  输入要学习的课时序号：如 1,3,5-8 或 A,C；all=全部；0=跳过本课程")
        raw = course_mod.read_line(">>> 请输入后回车: ", 300, self.log, "all").strip()
        if raw in ("0", "-", "none", "跳过", "skip"):
            self.log.info(f"【{course.name}】已跳过")
            return []
        return self._filter_lessons(chapters, raw, course, source="逐门指定")

    def _filter_lessons(self, chapters, spec, course, source=""):
        if course_mod.is_all_spec(spec):
            self.log.info(f"【{course.name}】课时范围：全部 {len(chapters)} 个")
            return chapters
        idx = course_mod.parse_index_spec_ordered(spec, len(chapters))
        if not idx:
            # 选择条件无效时不能扩大为全部课时，否则一次手误会执行整门课程。
            self.log.warning(f"【{course.name}】课时表达式「{spec}」未匹配到课时 → 跳过本课程，请检查表达式")
            return []
        chosen = [chapters[i - 1] for i in idx]
        self.log.info(
            f"【{course.name}】课时筛选{('（' + source + '）') if source else ''}："
            f"{len(chapters)} → {len(chosen)} 个（规则：{spec}）"
        )
        return chosen

    # ---------------- 章节 ----------------
    def _tree_page(self):
        """确保当前页面能看到章节树；必要时重新打开课程页。"""
        page = self.session.page
        if course_mod.find_chapters_frame(page) is not None:
            return page
        url = self.course.url or ""
        for _ in range(2):
            if not url:
                break
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=int(self.cfg.login.nav_timeout_ms))
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"打开课程页失败: {str(exc)[:80]}")
            page.wait_for_timeout(6000)
            if course_mod.find_chapters_frame(page) is not None:
                return page
        return page

    # 「未开放」单独列出即可覆盖 暂未开放/尚未开放/章节未开放 等所有变体；
    # 不用「未开始」等进度词，避免把正常待学章节误判成锁定而跳过。
    LOCK_MARKS = ("未开放", "不能查看", "暂不能学")

    def _chapter_locked(self, page):
        """判断当前知识点是否因平台限制"未开放"（新版界面会提示开放时间）。

        ★ 2026-11-25 修复卡死：旧版对 page.frames 每个 frame 做无超时的
          f.evaluate(读 innerText)。_open_chapter 每章循环调用它 8 次，
          视频 iframe 的 evaluate 一卡住就整轮挂起（日志停在「开始处理 X.X」）。
          改用 locator("body").inner_text(timeout=1500)——受超时约束，
          单个 frame 最多卡 1.5 秒，并跳过非 http 帧。
        """
        for f in course_mod.all_frames(page):
            try:
                url = (f.url or "").lower()
                if not url.startswith("http"):
                    continue
                txt = f.locator("body").inner_text(timeout=1500) or ""
            except Exception:  # noqa: BLE001
                continue
            if any(k in txt for k in self.LOCK_MARKS):
                return True
        return False

    def _open_chapter(self, ch, need_cards=True):
        """点击章节树里的知识点进入学习页，返回 (页面, cards 帧)。

        need_cards=False 用于橙色0/灰色章节：它们没有内容可学，不需要反复等内容帧。
        """
        # 锁定状态只属于本次打开尝试；任何提前返回都不能污染下一章节。
        self._last_locked = False
        log = self.log
        # ★ 心跳日志（INFO 级）：历史上多次卡在「开始处理 X.X」后再无输出。
        #   每条都跟在一个可能阻塞的调用之前，下一轮若再卡，日志最后一行
        #   就精确指出是哪个调用挂起，避免继续盲猜。
        log.info(f"  [心跳] 定位章节树 cur{ch.id}")
        page = self._tree_page()
        frame, el = course_mod.chapter_element(page, ch.id)
        if el is None:
            raise _ChapterNavigationError(f"未在章节树中找到目标知识点 (cur{ch.id})")
        log.info("  [心跳] 已定位章节元素，点击中")
        # 新版界面(mooc2-ans)点章节不会跳页，内容在同一帧里刷新 → 不必等跳转
        new_ui = "mooc2-ans" in (page.url or "")
        try:
            if new_ui:
                el.click(timeout=8000)
            else:
                page, _ = self.session.click_capture(page, el, wait_s=8)
        except Exception as exc:  # noqa: BLE001
            if _is_browser_gone(exc):
                raise
            raise _ChapterNavigationError(f"目标章节点击失败（{type(exc).__name__}）") from exc

        # 轮询"未开放"提示（通常 1~2 秒就出现，锁定章节可立刻收工）
        log.info("  [心跳] 点击完成，检查章节开放状态")
        self._last_locked = False
        for i in range(8):
            page.wait_for_timeout(500 if i else 800)
            self.popup.tick(page)
            if not course_mod.chapter_content(page, ch.id)[1] and self._chapter_locked(page):
                log.info("  该章节暂未开放（平台限制）→ 跳过")
                self._last_locked = True
                return page, None
        cards, different = course_mod.chapter_content(page, ch.id)
        if different:
            # 点击后有时仍停在上一节。只有链接自身能证明目标章节时才直接重开。
            try:
                original_url = getattr(frame, "url", "") or getattr(page, "url", "")
                href = urljoin(original_url, el.get_attribute("href") or "")
                target = urlsplit(href)
                if (target.scheme in ("http", "https")
                        and target.netloc == urlsplit(original_url).netloc
                        and course_mod.chapter_id_from_url(href) == str(ch.id)):
                    log.info("  点击后内容仍指向上一章节，按目标章节链接重新打开一次")
                    page.goto(href, wait_until="commit", timeout=12000)
            except Exception as exc:  # noqa: BLE001
                if _is_browser_gone(exc):
                    raise
                log.debug(f"  重开目标章节失败: {type(exc).__name__}")
            cards, different = course_mod.chapter_content(page, ch.id)
        self.session.keep_alive()
        if not need_cards:
            if different:
                raise _ChapterNavigationError("浏览器仍停留在其它章节，已停止推进")
            return page, None
        log.info("  [心跳] 开放检查完成，等待内容帧")
        for _ in range(8):
            if cards is not None and not different:
                break
            page.wait_for_timeout(2000)
            self.popup.tick(page)
            cards, different = course_mod.chapter_content(page, ch.id)
        if different:
            raise _ChapterNavigationError("点击后未切换到目标章节，未处理其它章节的内容")
        log.info(f"  [心跳] 内容帧{'已就绪' if cards is not None else '未找到'}")
        return page, cards

    def process_chapters(self):
        log, cfg = self.log, self.cfg
        page = self._tree_page()
        tree = course_mod.find_chapters_frame(page)
        chapters = course_mod.discover_chapters(page, log)
        self._chapters_cache = chapters
        if not chapters:
            dump = f"{cfg.output_dir}/structure_chapters.txt"
            course_mod.dump_structure(page, dump, log)
            self.report.add("课程", "章节解析", "manual", f"未解析到章节，结构已导出 {dump}")
            return
        # 权威状态：平台接口（每节点 total/finish/unfinish）；DOM 图标在部分课程不可靠
        st = course_mod.chapter_status(self.session, self.course, [c.id for c in chapters], log)
        if st:
            done = no_task = pending = missing = 0
            for c in chapters:
                v = st.get(c.id)
                if not v:
                    missing += 1
                    continue
                if int(v.get("total", 0) or 0) == 0 and int(v.get("unfinish", 0) or 0) == 0:
                    c.hint = -1                      # 无任务点：无需学习
                    no_task += 1
                elif int(v.get("unfinish", 0) or 0) == 0:
                    c.hint = 0                       # 已完成（对应树上绿色标记）
                    done += 1
                else:
                    c.hint = int(v["unfinish"])      # 待完成（对应树上橙色标记）
                    pending += 1
            log.info(
                f"平台状态（接口）：待完成 {pending} / 已完成 {done} / 无任务点 {no_task}"
                + (f" / 未返回 {missing}" if missing else "")
            )
            self.platform_done, self.platform_total = self._task_counts(st)
        else:
            log.info("平台状态：接口不可用，改用章节树标记判定")

        # 小圆是调度权威：绿色=完成，橙色 N=待完成，橙色 0=点进去下滑点「下一节」推进。
        circle = course_mod.discover_chapters(page, log, force=True)
        if circle:
            cmap = {c.id: c.hint for c in circle}
            counts = {"green": 0, "orange": 0, "orange0": 0, "locked": 0, "unknown": 0}
            for c in chapters:
                hint = cmap.get(c.id)
                if hint is None:
                    counts["unknown"] += 1
                    continue
                c.hint = hint
                if hint == 0:
                    counts["green"] += 1
                elif hint == -1:
                    counts["orange0"] += 1
                elif hint == course_mod.LOCKED_HINT:
                    counts["locked"] += 1
                else:
                    counts["orange"] += 1
            log.info(
                f"小圆状态：绿色 {counts['green']} / 橙色待完成 {counts['orange']}"
                f" / 橙色0 {counts['orange0']}"
                + (f" / 灰色未开放 {counts['locked']}（跳过）" if counts["locked"] else "")
                + (f" / 未知 {counts['unknown']}" if counts["unknown"] else "")
            )

        prog = course_mod.tree_progress(tree) if tree is not None else None
        if prog:
            log.info(f"章节树进度显示：已完成任务点 {prog[0]}/{prog[1]}")

        # 课时级筛选（全部 / 指定序号 / 逐门指定）——试运行也会生效，便于先看选定范围
        chapters = self._select_lessons(self.course, chapters)
        if not chapters:
            self.report.add(self.course.name, "课时选择", "skipped", "按选择跳过该课程")
            return

        if getattr(self.args, "dry_run", False):
            self._dry_run_chapters(chapters)
            return

        self._run_rounds(chapters)

    def _try_local_repair(self, ch, reason, note=""):
        """先唤起本机 WorkBuddy / TRAE 判断或维修；同一章节本 run 只试一次。"""
        lr = (self.cfg.safety.get("local_repair") or {}) if hasattr(self.cfg, "safety") else {}
        # 默认关闭：唤起 WorkBuddy 从未修好过，失败应直接转人工，不空等也不堆请求文件。
        if not bool(lr.get("enabled", False)):
            return False
        key = str(ch.id)
        if key in self._local_repair_attempted:
            return False
        self._local_repair_attempted.add(key)
        handled, detail = local_repair_mod.request_repair(
            lr, self.log, ROOT, ch, reason, note or self._last_chapter_note,
        )
        if handled:
            self.log.info(f"  本地助手已处理：{detail} → 重试当前章节")
            self.report.add(ch.title, "本地助手保底", "done", detail)
            return True
        self.log.warning(f"  本地助手未能处理：{detail} → 最后转人工")
        self.report.add(ch.title, "本地助手保底", "manual", f"未能处理：{detail}")
        return False

    def _run_rounds(self, chapters):
        """带重试的章节处理循环：未完成的知识点在本轮末尾重试（可单元测试）。"""
        log, cfg = self.log, self.cfg
        retry_rounds = int(cfg.safety.get("retry_rounds", 2) or 0)
        pending = list(chapters)
        aborted = False
        for rnd in range(1, retry_rounds + 2):
            if aborted or not pending:
                break
            if rnd > 1:
                log.info("=" * 62)
                log.info(f"第 {rnd} 轮：重试上一轮未完成的 {len(pending)} 个知识点"
                         f"（最多 {retry_rounds} 轮重试）")
                log.info("=" * 62)
                self.failed_chapters = []
            for i, ch in enumerate(pending, 1):
                if self._limit_reached():
                    log.warning(f"已达安全限制（{self.stop_reason}），停止处理剩余章节")
                    aborted = True
                    break
                # 会话健康检查：掉线则自动重登录，断网则等待恢复
                if not self._ensure_session("章节循环"):
                    self.stop_reason = "会话不可用"
                    log.error("会话不可用 → 暂停本轮（平台侧进度已保存，下次运行自动续跑）")
                    self.report.add(self.course.name, "会话中断", "manual",
                                    "掉线/断网未恢复，本轮暂停（已完成的不会重做）")
                    aborted = True
                    break
                log.info(
                    f"--- [第{rnd}轮 · 列表第 {i}/{len(pending)} 个 · 平台已完成 "
                    f"{self.platform_done}/{self.platform_total}] 开始处理：{ch.title} ---"
                )
                if cfg.course.skip_completed and ch.hint == 0:
                    self.report.add(ch.title, "章节", "skipped", "已完成（树上绿色标记 / 接口 finish=total）")
                    log.info("  已完成，跳过")
                    continue
                if ch.hint == course_mod.LOCKED_HINT:
                    self.report.add(ch.title, "章节", "skipped", "灰色未开放小圆，按规则跳过往下走")
                    log.info("  灰色未开放 → 跳过，继续下一章节")
                    continue
                if ch.hint == -1:
                    log.info("  橙色 0 → 按规则点进去，下滑找到「下一节」并点击")
                    status = self._advance_orange_zero(ch)
                    self.humanizer.task_interval(int(cfg.safety.min_task_interval_s))
                    if status == "manual":
                        if self._try_local_repair(ch, "橙色0章节未点到下一节", "下滑后未找到或未点到「下一节」"):
                            status = self._advance_orange_zero(ch)
                        if status == "manual":
                            # 兜底：任何推不动的橙色0章节都按「往下跳」处理，绝不中断整轮
                            self.report.add(ch.title, "橙色0推进", "skipped",
                                            "推进失败，按规则跳过往下走")
                            ch.hint = course_mod.LOCKED_HINT
                            self.skipped_this_run.append(ch.title)
                            continue
                    if status == "skipped":
                        # 进去后才发现是未开放：不门控、不停止，直接往下跳
                        ch.hint = course_mod.LOCKED_HINT
                        self.skipped_this_run.append(ch.title)
                        continue
                    ch.hint = -1
                    continue
                # 拟人化：进入章节前随机滚动页面
                self.humanizer.scroll(self.session.page)
                try:
                    status = self.process_chapter(ch)
                except RiskControlStop:
                    raise
                except Exception as exc:  # noqa: BLE001
                    if not _is_browser_gone(exc):
                        raise
                    # 浏览器被关掉了：继续跑只会对每个章节反复报错，纯浪费时间。
                    # 平台侧进度已保存，下次运行会自动续跑。
                    log.error("检测到浏览器已被关闭 → 立即停止本轮"
                              "（已完成的章节不会重做，下次运行自动续跑）")
                    self.report.add(self.course.name, "浏览器关闭", "manual",
                                    "浏览器被关闭，本轮停止（已完成进度已保存）")
                    self.stop_reason = "浏览器被关闭"
                    aborted = True
                    break
                # 章节之间的最小间隔（带随机抖动）
                self.humanizer.task_interval(int(cfg.safety.min_task_interval_s))
                # 默认直接转人工；只有显式开启 local_repair 才尝试修复并重试一次。
                if (str(ch.id) in self._popup_wrong_ids or str(ch.id) in self._submit_blocked_ids
                        or str(ch.id) in self._unconfirmed):
                    continue
                if status in ("manual", "failed"):
                    if self._try_local_repair(ch, "章节处理返回需人工/失败", self._last_chapter_note):
                        status = self.process_chapter(ch)
                        self.humanizer.task_interval(int(cfg.safety.min_task_interval_s))
                        if str(ch.id) in self._unconfirmed:
                            continue

                # 处理完复核小圆：未变绿的记为需人工并在本轮末尾重试，但不中断整轮；
                # 橙色 0 / 灰色未开放走专用跳过分支；--only 不做整课门控。
                locked_skip = bool(status == "skipped" and getattr(self, "_last_locked", False))
                placeholder_skip = bool(status == "skipped" and getattr(self, "_placeholder_skip", False))
                if locked_skip:
                    ch.hint = course_mod.LOCKED_HINT
                    log.info("  章节未开放（灰色小圆）→ 跳过，继续下一章节")
                elif placeholder_skip:
                    log.info("  占位章节按规则跳过（下次运行仍会重新探测是否能做）")
                elif not getattr(self.args, "only", "") and ch.hint not in (0, -1, course_mod.LOCKED_HINT):
                    state = ("橙色 0" if ch.hint == -1
                             else (f"橙色 {ch.hint}" if ch.hint else "状态未知"))
                    # 门控失败：默认直接转人工；只有显式开启 local_repair 才尝试修复。
                    if self._try_local_repair(ch, "小圆门控未通过", f"当前状态：{state}"):
                        fixed = self._verify_chapter(ch, rounds=1)
                        if isinstance(fixed, int):
                            ch.hint = fixed
                        repaired = ch.hint == 0
                        if ch.hint == -1:
                            repaired = self._advance_orange_zero(ch) == "done"
                        if repaired:
                            log.info("  本地助手处理后已满足通行条件 → 继续")
                            continue
                    log.warning(
                        f"  小圆门控未通过（当前 {state}）→ 记为需人工，继续后续章节"
                    )
                    self.report.add(ch.title, "小圆门控", "manual",
                                    f"小圆未变绿且不是橙色 0（当前 {state}），本轮记为需人工并在末尾重试，不中断整轮")
                    self._record_chapter(ch, "failed" if status == "failed" else "manual",
                                         f"小圆门控未通过（{state}）")
                    if all(c.id != ch.id for c in self.failed_chapters):
                        self.failed_chapters.append(ch)
                    continue
            # 平台拦截过提交的题目本 run 不再自动重提，避免连续交白卷。
            # 按 id 去重：同一章节可能同时被「处理失败」和「门控失败」登记，别重复重试。
            seen_ids, pending = set(), []
            for c in self.failed_chapters:
                if (c.hint in (0, course_mod.LOCKED_HINT)
                        or str(c.id) in self._unconfirmed
                        or str(c.id) in self._submit_blocked_ids
                        or str(c.id) in self._popup_wrong_ids
                        or c.id in seen_ids):
                    continue
                seen_ids.add(c.id)
                pending.append(c)
            if pending and not aborted:
                log.info(f"本轮结束：仍有 {len(pending)} 个知识点未完成"
                         f"（{ '、'.join(c.title[:18] for c in pending[:6]) }…）")

            if self.failed_chapters:
                seen_f = set()
                uniq_f = []
                for c in self.failed_chapters:
                    if c.id not in seen_f:
                        seen_f.add(c.id)
                        uniq_f.append(c)
                log.warning("=" * 62)
                log.warning(f"注意：以下 {len(uniq_f)} 个知识点仍未完成（平台未变绿），"
                            f"下次运行会自动重试：")
                for c in uniq_f[:12]:
                    log.warning(f"    ✘ {c.title}")
                log.warning("=" * 62)

    def _dry_run_chapters(self, chapters):
        log, cfg = self.log, self.cfg
        log.info("=== DRY-RUN：只扫描结构，不会真的学习 ===")
        for ch in chapters:
            flag = "已完成" if ch.hint == 0 else (f"未完成 {ch.hint}" if ch.hint else "状态未知")
            print(f"[章节] {ch.title}  (id={ch.id}, {flag})")
        if chapters:
            try:
                page, cards = self._open_chapter(chapters[0])
                ctype = course_mod.card_type(cards) if cards is not None else "unknown"
                print(f"\n首个知识点任务点类型: {ctype}")
                if cards is not None:
                    subs = cards.evaluate(
                        "() => Array.from(document.querySelectorAll('iframe')).map(x => x.getAttribute('src')||'')"
                    ) or []
                    for s in subs:
                        print("   iframe:", s[:110])
                    course_mod.dump_structure(cards, f"{cfg.output_dir}/structure_cards_example.txt", log)
                course_mod.dump_structure(page, f"{cfg.output_dir}/structure_page_example.txt", log)
            except RiskControlStop:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning(f"示例结构导出失败: {exc}")
        print("\n确认清单无误后去掉 --dry-run 正式运行。")

    # 答题入口关键词（顺序即优先级：越靠前越像“本章节的测验”）
    QUIZ_ENTRY_KWS = ('章节测验', '章节测试', '单元测验', '随堂测验', '章节作业',
                      '测验', '作业', '考试', '开始答题', '继续答题', '去答题', '去完成')
    JS_QUIZ_CANDIDATES = r"""
    (kws) => {
      // 收集“能打开答题页”的入口并按相似度评分，返回前 6 个。
      // 教训（国家安全教育课实测）：章节名叫「2.5 章节测验」时，页面里到处都是
      // 这几个字——标题栏、侧边目录、顶栏跳转——旧的“第一个命中”逻辑点中的
      // 是标题/目录项，答题页根本打不开，程序却在原地空找两分钟，
      // 用户看到的就是“卡在那边不做题”。
      const bad = ['查看','已完成','已提交','重做','再做','成绩','得分','解析','答案','未开始',
                   '返回','上一节','下一节','目录','讨论','笔记','标注'];
      const banArea = 'header,footer,nav,aside,[class*="nav"],[class*="menu"],'
        + '[class*="footer"],[class*="header"],[class*="sidebar"],[class*="crumb"],'
        + '[class*="tab-bar"],[class*="Catalog"],[class*="catalog"],[class*="posChapter"],'
        + '[class*="subNav"],[class*="prev_title"],[class*="prev_next"],[class*="tips"]';
      const out = [];
      const seen = new Set();
      const els = Array.from(document.querySelectorAll('a,button,div,span,li,p'));
      for (const el of els) {
        const raw = (el.innerText || '').replace(/\s+/g, '').trim();
        if (!raw || raw.length > 16) continue;
        const kw = kws.find(k => raw.includes(k));
        if (!kw) continue;
        if (bad.some(b => raw.includes(b))) continue;
        if (el.offsetParent === null) continue;
        if (el.closest(banArea)) continue;
        let s = 0;
        if (raw === kw) s += 6;                          // 文字恰是“章节测验/作业”本体
        if (/开始|立即|进入|继续|去/.test(raw)) s += 4;   // “开始答题/继续作答/去完成”最像入口
        const lcls = (' ' + (typeof el.className === 'string' ? el.className : '') + ' ')
          .toLowerCase();
        if (/insert|attach|job|exam|test|homework/.test(lcls)) s += 5;  // 任务点卡片容器
        if (el.tagName === 'A' || el.tagName === 'BUTTON' || el.getAttribute('onclick')
            || getComputedStyle(el).cursor === 'pointer') s += 2;
        const childHit = Array.from(el.children).some(c =>
          ((c.innerText || '') + '').replace(/\s+/g, '').includes(kw));
        if (!childHit) s += 2; else s -= 2;              // 叶子优先；大容器降权
        const r = el.getBoundingClientRect();
        if (r.width * r.height > 120000) s -= 4;
        const target = el.querySelector('a, [onclick]') || el;
        if (seen.has(target)) continue;
        seen.add(target);
        out.push({el: target, s});
      }
      out.sort((a, b) => b.s - a.s);
      return out.slice(0, 6).map(o => o.el);
    }
    """

    JS_QUIZ_TABS = r"""
    () => {
      // 知识点页的任务点标签：<li id="dct1" onclick="changeDisplayContent(1,...)">1章节测验</li>
      // 除测验外，还要认「微课视频」这类标签（否则只做第一个"学习目标"标签，视频永远不播）
      const li = Array.from(document.querySelectorAll(
          '#prev_tab li, .prev_list li, [id^="dct"]'));
      const out = [];
      li.forEach(e => {
        const t = (e.innerText || '').replace(/\s+/g, '');
        if (!t || t.length > 20) return;
        if (e.offsetParent === null) return;
        // 音频导学也是 video.js 播放器（modules/audio），必须当视频处理，否则永远不播
        if (!/视频|微课|音频|听力|听书|测验|作业|考试|学习目标|文档/.test(t)) return;
        let kind = 'doc';
        if (/视频|微课|音频|听力|听书/.test(t)) kind = 'video';
        else if (/测验|作业|考试/.test(t)) kind = 'quiz';
        else if (/学习目标/.test(t)) kind = 'goal';
        out.push({id: e.id || '', text: t, kind});
      });
      return out;
    }
    """

    # 章节内多页内容（页签是纯数字 1 / 2 / 3，不带"视频/测验"文字）
    # 实测：这类章节 platform 端 totalcount=2，只做第 1 页的视频会永远停在 1/2
    JS_PAGE_TABS = r"""
    () => {
      const lis = Array.from(document.querySelectorAll('.prev_list li, #prev_list li'));
      const vis = lis.filter(e => e.offsetParent !== null);
      return vis.map((e, i) => ({
        idx: i,
        label: (e.innerText || '').replace(/\s+/g, '').slice(0, 4),
        active: /active/.test(e.className || '')
      }));
    }
    """

    # 内容都做完后，用于推进到下一块的可见入口。
    ADVANCE_MARKS = ("下一节", "下一章", "继续学习", "下一步")
    JS_ADVANCE_CANDIDATES = r"""
    (marks) => {
      // 收集所有可见的推进入口并按"像不像翻块按钮"评分，返回前 6 个。
      // 背景：超星页面多用 jQuery 事件委托绑定点击，按钮本身常常没有
      // onclick/role/cursor 特征；旧版"必须可点击 + 父元素带匹配子元素就跳过"
      // 的硬过滤会把父子全排除，表现为"看得到下一节，程序却找不到"。
      const bad = ['上一节', '上一章', '返回', '关闭', '取消', '上一题', '上一页', '提交', '交卷'];
      const picked = [];
      const seen = new Set();
      const textOf = (el) => {
        let t = el.tagName === 'INPUT' ? (el.value || '') : (el.innerText || '');
        t = (t || '').replace(/\s+/g, '');
        if (!t) t = ((el.getAttribute('title') || '') + (el.getAttribute('aria-label') || ''))
          .replace(/\s+/g, '');
        return t;
      };
      const visible = (el) => {
        const r = el.getBoundingClientRect();
        if (r.width < 4 || r.height < 4) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden'
          && st.pointerEvents !== 'none';
      };
      // 1) 文本命中的候选（不再硬性要求"可点击"：点子元素会冒泡到父级委托 handler）
      const els = Array.from(document.querySelectorAll(
        'a,button,input[type=button],input[type=submit],div,span,li'));
      for (const el of els) {
        if (seen.has(el)) continue;
        const txt = textOf(el);
        if (!txt || txt.length > 14) continue;
        if (bad.some(b => txt.includes(b)) || el.matches('input[type=submit],button[type=submit]')) continue;
        const mk = marks.findIndex(m => txt.includes(m));
        if (mk < 0) continue;
        if (!visible(el) || el.disabled === true) continue;
        let s = Math.max(0, 8 - mk * 2);              // 关键词越靠前越优先
        if (txt === marks[mk]) s += 6;                // 文字完全等于关键词，最像按钮本体
        const cls = (' ' + (typeof el.className === 'string' ? el.className : '')
          + ' ' + (el.id || '')).toLowerCase();
        if (/prev_next|next|jb_btn/.test(cls)) s += 4;
        if (['A', 'BUTTON', 'INPUT'].includes(el.tagName)) s += 2;
        if (el.getAttribute('onclick') || el.getAttribute('role') === 'button'
            || getComputedStyle(el).cursor === 'pointer') s += 2;
        const childMatch = Array.from(el.children).some(c => {
          const t = textOf(c);
          return t && marks.some(m => t.includes(m));
        });
        if (!childMatch) s += 3; else s -= 2;         // 叶子优先；大容器降权但不再直接排除
        const r = el.getBoundingClientRect();
        const area = r.width * r.height;
        if (area > 120000) s -= 4;                    // 近全屏的大容器基本不是按钮
        else if (area < 60000) s += 1;
        picked.push({el, s});
        seen.add(el);
      }
      // 2) 无文字的结构候选（箭头图标按钮：class/id 词根含 next / prevnext）
      for (const el of Array.from(document.querySelectorAll('a,button,div,span,li'))) {
        if (seen.has(el)) continue;
        const cls = ' ' + (typeof el.className === 'string' ? el.className : '')
          + ' ' + (el.id || '') + ' ';
        const tokens = cls.toLowerCase().split(/[\s_:-]+/).filter(Boolean);
        const hit = tokens.some(tk => tk === 'next' || tk === 'prevnext'
          || tk.startsWith('next') || tk.endsWith('next'));
        if (!hit) continue;
        if (!visible(el) || el.disabled === true) continue;
        const txt = textOf(el);
        if (bad.some(b => txt.includes(b)) || el.matches('button[type=submit]')) continue;
        seen.add(el);
        picked.push({el, s: 5});                      // 图标按钮排在文字精确命中之后
      }
      picked.sort((a, b) => b.s - a.s);
      return picked.slice(0, 6).map(o => o.el);
    }
    """

    JS_PAGE_STATE = r"""
    () => {
      // 页面指纹：标题 / 激活页签 / 内容 iframe / 正文摘要。
      // 数字统一归为 #：播放器计时文案每秒都在变，否则指纹永远"有变化"。
      const clean = (s) => (s || '').replace(/\s+/g, '').replace(/\d+/g, '#');
      const t = document.querySelector('.prev_title');
      const active = Array.from(document.querySelectorAll('li.active'))
        .map(e => clean(e.innerText).slice(0, 10)).join('|');
      const ifr = Array.from(document.querySelectorAll('iframe'))
        .map(i => clean(i.getAttribute('src')).slice(0, 100)).slice(0, 4).join('||');
      const body = clean(document.body ? document.body.innerText : '').slice(0, 300);
      return (t ? clean(t.innerText) : '') + '@' + active + '@' + ifr + '@' + body;
    }
    """

    def _page_tabs(self, page):
        """章节内多页签信息；只有 2 页以上才返回（单页返回空列表）。"""
        for f in course_mod.all_frames(page):
            try:
                meta = f.evaluate(self.JS_PAGE_TABS) or []
            except Exception:  # noqa: BLE001
                continue
            if len(meta) > 1:
                return meta
        return []

    def _goto_page(self, page, idx):
        """切到章节内第 idx 页（0 基），返回切换后的内容帧。"""
        clicked = False
        for f in course_mod.all_frames(page):
            try:
                els = [e for e in f.query_selector_all(".prev_list li, #prev_list li") if e.is_visible()]
            except Exception:  # noqa: BLE001
                continue
            if len(els) > 1 and idx < len(els):
                try:
                    els[idx].click(timeout=5000)
                    clicked = True
                except Exception:  # noqa: BLE001
                    try:
                        self.session.click_capture(page, els[idx], wait_s=6)
                        clicked = True
                    except Exception as exc:  # noqa: BLE001
                        self.log.warning(f"     切换到第 {idx + 1} 页失败: {str(exc)[:50]}")
                if clicked:
                    page.wait_for_timeout(4000)
                    self.popup.tick(page)
                break
        if not clicked:
            return None
        for _ in range(6):
            cards = course_mod.find_content_frame(page)
            if cards is not None:
                return cards
            page.wait_for_timeout(800)
        return None

    def _chapter_title(self, page):
        """当前知识点标题，用于区分「下一节」是翻内容块还是跳知识点。"""
        for f in course_mod.all_frames(page):
            try:
                t = f.evaluate(
                    "() => { const e = document.querySelector('.prev_title');"
                    " return e ? (e.innerText || '').trim() : ''; }"
                )
            except Exception:  # noqa: BLE001
                continue
            if t:
                return str(t).strip()
        return ""

    def _advance_candidates(self, page, marks=None):
        """收集各帧里所有可见的推进入口（下一节/继续/图标箭头），按相似度排序。

        旧版只取文档序第一个命中，既容易漏（过滤过严）也容易抓错（推荐位里的
        "继续学习"大卡片）；现在综合评分、逐个候选点击并验证效果。
        """
        out = []
        for f in course_mod.all_frames(page):
            try:
                arr = f.evaluate_handle(self.JS_ADVANCE_CANDIDATES, list(marks or self.ADVANCE_MARKS))
                count = int(arr.evaluate("a => a.length") or 0)
            except Exception:  # noqa: BLE001
                continue
            for i in range(count):
                try:
                    el = arr.evaluate_handle("(a, i) => a[i]", i).as_element()
                except Exception:  # noqa: BLE001
                    el = None
                if el is None:
                    continue
                try:
                    desc = (el.inner_text() or el.get_attribute("class") or "?").strip()[:14]
                except Exception:  # noqa: BLE001
                    desc = ""
                out.append((desc or "(图标按钮)", el))
        return out[:8]

    def _page_state(self, page):
        """页面指纹；发生变化即认为点击起了作用（翻块/切页签/弹窗/换内容帧）。"""
        parts = []
        for f in course_mod.all_frames(page):
            try:
                sig = f.evaluate(self.JS_PAGE_STATE)
            except Exception:  # noqa: BLE001
                continue
            if sig:
                parts.append(str(sig))
        return " ;; ".join(parts)

    def _scroll_to_bottom_for_next(self, page):
        """橙色0章节：把当前页和常见滚动容器都拉到底，方便露出「下一节」。"""
        for _ in range(4):
            try:
                page.mouse.wheel(0, 1800)
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(350)
        for f in course_mod.all_frames(page):
            try:
                f.evaluate(
                    "() => { try { window.scrollTo(0, document.documentElement.scrollHeight"
                    " || document.body.scrollHeight); } catch (e) {}"
                    " document.querySelectorAll('[class*=\"content\"], [class*=\"scroll\"],"
                    " [class*=\"main\"], iframe').forEach(e => {"
                    " try { e.scrollTop = e.scrollHeight; } catch (_) {} }); return true; }"
                )
            except Exception:  # noqa: BLE001
                continue
        self.popup.tick(page)

    def _advance_orange_zero(self, ch):
        """橙色小圆数字为 0：点进去、下滑、直接点「下一节」推进。

        若实际是「灰色未开放」章节（树上小圆灰色、页面提示未开放），按用户规则
        直接跳过往下走，不唤起本地助手、也不停止后续章节。
        """
        log = self.log
        try:
            page, _ = self._open_chapter(ch, need_cards=False)
        except _ChapterNavigationError as exc:
            self.report.add(ch.title, "章节切换", "manual", str(exc))
            return "manual"
        if getattr(self, "_last_locked", False):
            log.info("  该章节未开放（灰色小圆）→ 跳过，继续下一章节")
            ch.hint = course_mod.LOCKED_HINT
            self.report.add(ch.title, f"[未开放] {ch.title[:50]}", "skipped",
                            "灰色未开放小圆，按规则跳过")
            return "skipped"
        self._scroll_to_bottom_for_next(page)
        if not self._click_next_block(page, marks=("下一节", "下一章")):
            # 橙色 0 / 灰色小圆本身没有任务点，推不动就按用户规则「往下跳」：
            # 记一笔跳过并继续后续章节，不因单个章节停掉整轮、也不唤起本地助手。
            locked = self._chapter_locked(page)
            why = "页面提示未开放" if locked else "灰色/无任务点章节，没有「下一节」入口"
            log.info(f"  橙色0章节推不动（{why}）→ 跳过，继续后续章节")
            ch.hint = course_mod.LOCKED_HINT
            self.report.add(ch.title, "橙色0推进", "skipped",
                            f"{why}，按规则跳过往下走")
            return "skipped"
        page.wait_for_timeout(1200)
        self.popup.tick(page)
        self.report.add(ch.title, "橙色0推进", "done", "已点进去、下滑并点击「下一节」")
        log.info("  橙色0章节已按规则点「下一节」推进")
        return "done"

    def _click_next_block(self, page, marks=None):
        """点「下一节」等推进入口；只有页面确认发生变化才返回 True。

        三层保险：
        1) 多候选评分排序（文本 + 结构图标），不再依赖单一旧版 class；
        2) 常规点击失败（被遮挡/超时）→ JS 合成点击兜底，事件冒泡触发委托 handler；
        3) 点完用页面指纹验证效果；没变化就换下一个候选，不再"点一次就算成功"。
        """
        cands = self._advance_candidates(page, marks)
        if not cands:
            return False
        state0 = self._page_state(page)
        try:
            pages_before = {id(p) for p in self.session.context.pages}
        except Exception:  # noqa: BLE001
            pages_before = set()
        for desc, el in cands:
            if "提交" in desc or "交卷" in desc:
                continue
            clicked = False
            try:
                el.scroll_into_view_if_needed(timeout=2500)
            except Exception:  # noqa: BLE001
                pass
            try:
                if getattr(self.session, "humanizer", None) is not None:
                    clicked = bool(self.session.humanizer.click(page, el, timeout=6000))
                else:
                    el.click(timeout=6000)
                    clicked = True
            except Exception as exc:  # noqa: BLE001
                self.log.debug(f"  推进入口[{desc}]常规点击失败: {str(exc)[:60]}")
            if not clicked:
                # 合成点击：绕开 Playwright 的可点性检查（遮挡/出视口），直接派发 DOM 事件
                try:
                    el.evaluate(
                        "e => { try { e.scrollIntoView({block: 'center'}); } catch (_) {}"
                        " e.click(); }"
                    )
                    clicked = True
                except Exception as exc:  # noqa: BLE001
                    self.log.debug(f"  推进入口[{desc}]合成点击失败: {str(exc)[:60]}")
                    continue
            # 点击后轮询数秒：翻块 / 新标签页 / 弹窗引起的指纹变化都算推进成功
            for _ in range(8):
                page.wait_for_timeout(750)
                self.popup.tick(page)
                try:
                    for p in self.session.context.pages:
                        if id(p) not in pages_before:
                            try:
                                p.bring_to_front()
                            except Exception:  # noqa: BLE001
                                pass
                            self.log.info(f"  「下一节」类入口在新标签页打开（来自 [{desc}]）")
                            return True
                except Exception:  # noqa: BLE001
                    pass
                if self._page_state(page) != state0:
                    self.log.info(f"  已点击推进入口: {desc}")
                    return True
            # 当前候选点了没效果 → 换下一个（可能是页面上另一个"下一节"入口）
        return False

    def _continue_next_block(self, ch, page, max_steps=3):
        """做完测验/视频后用「下一节」继续本章节剩余内容块。

        实测「1.1 导论」：页内先给了答题入口，程序做完 3 题后就在原地复核，
        本知识点后面还有内容却没继续——用户看到的是"答完题卡住不动"。
        部分章节的内容块不用 1/2 页签，只能靠「下一节」切换。
        返回是否处理到了新内容。
        """
        log = self.log
        did = False
        for step in range(1, max_steps + 1):
            before = self._chapter_title(page)
            if not self._click_next_block(page):
                return did
            after = self._chapter_title(page)
            if before and after and before != after:
                log.info(f"  「下一节」跳到了其它知识点（{after}）→ 回到原章节继续")
                self._open_chapter(ch)
                return did
            # 点击生效后内容帧要几秒才重新注册；找不到就直接放弃会误判"没新内容"
            cards = None
            for _ in range(5):
                cards, different = course_mod.chapter_content(page, ch.id)
                if different:
                    return did
                if cards is not None:
                    break
                page.wait_for_timeout(1000)
                self.popup.tick(page)
            if cards is None:
                log.info("  等待后仍未找到新内容帧 → 停止继续翻块")
                return did
            entry_host = None if str(ch.id) in self._submit_blocked_ids else self._try_open_quiz(page)
            if entry_host is not None:
                log.info(f"  「下一节」第 {step} 块：有答题入口 → 处理")
                s, n = self._handle_quiz(entry_host, ch)
            else:
                t = course_mod.card_type(cards)
                log.info(f"  「下一节」第 {step} 块：类型 {t} → 处理")
                s, n = self._handle_card(page, cards, t, ch)
            log.info(f"     → {s} | {str(n)[:70]}")
            if s == "manual":
                log.info("     当前块需人工处理 → 不继续点击提交/下一节，避免误交")
                return did
            if s in ("done", "failed"):
                did = True
            h = self._verify_chapter(ch, rounds=1)
            if isinstance(h, int) and h == 0:
                return True
        return did

    @staticmethod
    def _page_media_finished(cards_frame):
        """该页的**音视频任务点**是否都已显示完成——用于跳过无谓的重播。

        返回 True   = 本页确实含音视频任务卡，且它们全部带 ans-job-finished
        返回 False  = 本页没有音视频任务卡（纯测验/文档页）/ 仍有未完成音视频
                      / 非卡片布局读不准  → 都不跳过，交给后续正常流程

        ★ 2026-11-25 二次修正：v1.2.0 初版只要「没有未完成音视频」就返回 True，
          结果纯测验页（根本没有音视频卡片）也被判成「音视频已完成」而跳过，
          导致第 2 页的章节测验压根没做。现在必须「本页确实含音视频卡片」
          才允许跳过，纯测验页一律返回 False 让它走答题流程。
        """
        if cards_frame is None:
            return False
        try:
            cards = cards_frame.query_selector_all(".ans-attach-ct")
        except Exception:  # noqa: BLE001
            return False
        if not cards:
            return False        # 非卡片布局：读不准，保守处理

        has_media = False
        media_unfinished = False
        for card in cards:
            try:
                cls = (card.get_attribute("class") or "").lower()
                iframe = card.query_selector("iframe")
                src = (iframe.get_attribute("src") or "").lower() if iframe else ""
            except Exception:  # noqa: BLE001
                continue
            is_media = ("modules/video" in src or "ans-insertvideo" in src
                        or "modules/audio" in src or "insertaudio" in src)
            if not is_media:
                continue
            has_media = True
            if "ans-job-finished" not in cls:
                media_unfinished = True
                break
        # 只有「含音视频卡片」且「全部已完成」才允许跳过
        return has_media and not media_unfinished

    def _should_handle(self, ctype):
        """所有分派路径共用的 --only 过滤，避免标签页/任务中心绕过限制。"""
        only = getattr(self.args, "only", "")
        if not only:
            return True
        normalized = {"audio": "video", "read": "document"}.get(ctype, ctype)
        return normalized == only

    def _play_video_here(self, page, ch):
        """在当前标签页里播视频（新版知识点页的视频在 knowledge/cards 帧内）。"""
        if not self._should_handle("video"):
            return "skipped", f"被 --only={self.args.only} 过滤"
        cards, different = course_mod.chapter_content(page, ch.id)
        if different:
            raise _ChapterNavigationError("播放器仍属于其它章节，停止播放")
        live = self._handle_live(page, ch, scope=cards)
        if live is not None:
            return live
        self.task_count += 1
        self.humanizer.scroll(page)
        if cards is not None and course_mod.chapter_id_from_url(cards.url) == str(ch.id):
            page = _FrameScope(page, cards, self._frame_subtree(cards))
        return video_mod.play_video(
            self.session, self.cfg, self.log, page, self.popup, None,
            keepalive=self._ensure_session,
        )

    def _browse_here(self, page, ch):
        """当前标签页是文档/正文 → 滚动浏览。"""
        if not self._should_handle("document"):
            return "skipped", f"被 --only={self.args.only} 过滤"
        live = self._handle_live(page, ch)
        if live is not None:
            return live
        self.task_count += 1
        self.humanizer.scroll(page)
        return document_mod.browse_document(self.session, self.cfg, self.log, page, self.popup, None)

    def _quiz_tabs(self, page):
        """取知识点页里的"测验"标签页（返回 [(frame, li元素句柄)]）。"""
        out = []
        for f in course_mod.all_frames(page):
            try:
                meta = f.evaluate(self.JS_QUIZ_TABS) or []
            except Exception:  # noqa: BLE001
                continue
            for m in meta:
                sel = f"#{m['id']}" if m.get("id") else ""
                if not sel:
                    continue
                try:
                    el = f.query_selector(sel)
                    if el is not None:
                        out.append((f, el, m.get("text", ""), m.get("kind", "doc")))
                except Exception:  # noqa: BLE001
                    continue
        # 去重（同一标签可能在多个帧里出现）
        seen, uniq = set(), []
        for item in out:
            if item[2] in seen:
                continue
            seen.add(item[2])
            uniq.append(item)
        return uniq

    def _quiz_entry_candidates(self, page):
        """收集各帧里的答题入口候选（内容帧优先），按“最像真入口”排序。

        旧的 _find_quiz_entry 按文档序取第一个命中：章节本身就叫「章节测验」时，
        命中的往往是标题/侧边目录/顶栏跳转，点了打不开答题页。
        """
        frames = course_mod.all_frames(page)

        def frame_order(f):
            try:
                if f is page.main_frame:
                    return 2      # 主框架里的“测验”字样多半是标题/目录，放最后
            except Exception:  # noqa: BLE001
                pass
            try:
                url = (f.url or "").lower()
            except Exception:  # noqa: BLE001
                url = ""
            if "cards" in url or "knowledge" in url:
                return 0          # 内容帧里的入口最可能是真卡片
            return 1

        frames.sort(key=frame_order)
        out = []
        for f in frames:
            try:
                arr = f.evaluate_handle(self.JS_QUIZ_CANDIDATES, list(self.QUIZ_ENTRY_KWS))
                count = int(arr.evaluate("a => a.length") or 0)
            except Exception:  # noqa: BLE001
                continue
            for i in range(count):
                try:
                    el = arr.evaluate_handle("(a, i) => a[i]", i).as_element()
                except Exception:  # noqa: BLE001
                    el = None
                if el is None:
                    continue
                try:
                    desc = (el.inner_text() or "").strip()[:12]
                except Exception:  # noqa: BLE001
                    desc = ""
                out.append((desc or "(无文字入口)", el))
        return out[:8]

    def _try_open_quiz(self, page):
        """逐个尝试答题入口，验证答题帧真的出现才算打开成功；返回答题宿主页。

        旧版点一个候选就交给 _handle_quiz 空找 2 分钟；现在点了没反应会自动
        换下一个候选（这就是“卡在那边不做题”的主因）。
        """
        # 0) 答题页可能已经内嵌在当前页（insertwork/work 帧直接加载）→ 无需点击
        host, _ = self._locate_quiz(page)
        if host is not None:
            self.log.info("  答题页已内嵌在当前页 → 直接处理")
            return host
        cands = self._quiz_entry_candidates(page)
        if not cands:
            return None
        for desc, el in cands[:6]:
            try:
                before = {id(p) for p in self.session.context.pages}
            except Exception:  # noqa: BLE001
                before = set()
            try:
                qp, _ = self.session.click_capture(page, el, wait_s=6)
            except Exception as exc:  # noqa: BLE001
                self.log.debug(f"  答题入口[{desc}]点击失败: {str(exc)[:60]}")
                continue
            # 等答题帧加载（慢网时太短会误判“没打开”，进而误关刚开的答题标签）
            qp.wait_for_timeout(3500)
            self.popup.tick(qp)
            host, _ = self._locate_quiz(qp)
            if host is not None:
                self.log.info(f"  已打开答题页（入口: {desc}）")
                return host
            # 这个入口没打开答题页 → 关掉可能误开的新标签，换下一个候选
            try:
                for p in self.session.context.pages:
                    if id(p) not in before:
                        self.session.close_page(p)
            except Exception:  # noqa: BLE001
                pass
            self.log.debug(f"  答题入口[{desc}]未打开答题页 → 换下一个候选")
        return None

    def _frame_of_iframe(self, page, iframe):
        """拿到任务卡 iframe 的 content_frame；必要时点一下触发懒加载。"""
        if iframe is None:
            return None
        try:
            frame = iframe.content_frame()
        except Exception:  # noqa: BLE001
            frame = None
        if frame is not None:
            return frame
        for _ in range(4):
            try:
                iframe.scroll_into_view_if_needed(timeout=2500)
                iframe.click(timeout=2500)
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(1200)
            try:
                frame = iframe.content_frame()
            except Exception:  # noqa: BLE001
                frame = None
            if frame is not None:
                return frame
        return None

    def _process_attachment_cards(self, ch, page, cards):
        """按 jobid 逐个处理“大任务点里的小任务点”。

        橙色小圆数字 = 剩余小任务点数。权威来源是 `mArg.attachments`：
        每个视频/文档有独立 jobid、isPassed、attDuration。旧逻辑只认第一个
        videoContainer，结果一直重播已完成的 516s 视频，另外 3 个根本没打开。
        """
        log = self.log
        # ★ 心跳日志：历史上「开始处理 X.X」后曾永久卡住（evaluate 无超时），
        #   加这两条把 card_jobs / 完成度探测分开，下一轮若再卡能立刻定位。
        log.info("  [心跳] 读取 mArg.attachments…")
        jobs = course_mod.card_jobs(cards)
        log.info(f"  [心跳] attachments 读取完成（{len(jobs)} 个），探测完成度…")
        ratio = video_mod.detect_completion_ratio(page, default=None)
        log.info("  [心跳] 完成度探测完成")
        results = []
        total = 0
        ctype = "video"
        filtered_out = False

        if jobs:
            todo = [j for j in jobs
                    if not j["passed"] and j["kind"] in ("video", "audio", "document")]
            total = len(todo)
            ctype = "document" if all(j["kind"] == "document" for j in todo) else "video"
            if not todo:
                return "done", "小任务点全部已完成", "video"
            log.info(f"  发现 {total} 个未完成小任务点（橙色数字={ch.hint}）→ 按 jobid 逐个打开")
            for idx, job in enumerate(todo, 1):
                target_id = job["jobid"]
                page_i = page
                if idx > 1:
                    try:
                        page_i, cards_i = self._open_chapter(ch)
                        fresh = course_mod.card_jobs(cards_i)
                        job = next((x for x in fresh if x["jobid"] == target_id), None)
                    except RiskControlStop:
                        raise
                    except Exception:  # noqa: BLE001
                        job = None
                    if job is None or job["passed"]:
                        continue
                kind = job["kind"]
                if not self._should_handle("document" if kind == "document" else "video"):
                    filtered_out = True
                    continue
                card, iframe = job.get("card"), job.get("iframe")
                try:
                    icon = card.query_selector(".ans-job-icon") if card else None
                    if icon is not None:
                        icon.click(timeout=2000)
                        page_i.wait_for_timeout(2500)
                except Exception:  # noqa: BLE001
                    pass
                frame = self._frame_of_iframe(page_i, iframe)
                if frame is None:
                    log.warning(f"   [{idx}/{total}] {job['name'][:24]} iframe 未就绪 → 跳过")
                    results.append(("manual", "iframe 未就绪"))
                    continue
                scope = _FrameScope(page_i, frame)
                self.task_count += 1
                self.humanizer.scroll(scope)
                log.info(f"   [{idx}/{total}] {job['name'][:28]}（{job['duration']}s）→ 播放/阅读")
                if kind in ("video", "audio"):
                    st, note = video_mod.play_video(
                        self.session, self.cfg, log, scope, self.popup, None,
                        completion_ratio=ratio, expected_duration=job.get("duration"),
                        keepalive=self._ensure_session,
                    )
                else:
                    st, note = document_mod.browse_document(
                        self.session, self.cfg, log, scope, self.popup, None,
                    )
                log.info(f"     → {st} | {str(note)[:80]}")
                results.append((st, note))
                hint_i = self._verify_chapter(ch, rounds=1)
                if isinstance(hint_i, int) and hint_i == 0:
                    break
        else:
            items = course_mod.unfinished_task_cards(cards)
            total = len(items)
            ctype = "document" if all(k == "document" for _, k, _ in items) else "video"
            if not items:
                return None
            log.info(f"  发现 {total} 个未完成任务卡（橙色数字={ch.hint}）→ 逐卡处理")
            for idx, (_card, kind, iframe) in enumerate(items, 1):
                if not self._should_handle("document" if kind == "document" else "video"):
                    filtered_out = True
                    continue
                frame = self._frame_of_iframe(page, iframe)
                if frame is None:
                    results.append(("manual", "iframe 未就绪"))
                    continue
                scope = _FrameScope(page, frame)
                self.task_count += 1
                self.humanizer.scroll(scope)
                if kind in ("video", "audio"):
                    st, note = video_mod.play_video(
                        self.session, self.cfg, log, scope, self.popup, None,
                        completion_ratio=ratio, keepalive=self._ensure_session,
                    )
                else:
                    st, note = document_mod.browse_document(
                        self.session, self.cfg, log, scope, self.popup, None,
                    )
                results.append((st, note))
                hint_i = self._verify_chapter(ch, rounds=1)
                if isinstance(hint_i, int) and hint_i == 0:
                    break

        if not results:
            if filtered_out:
                return "skipped", f"被 --only={self.args.only} 过滤", ctype
            return None
        statuses = [s for s, _ in results]
        status = "failed" if "failed" in statuses else ("done" if "done" in statuses else "manual")
        popup_failure = next((n for _, n in results if video_mod.POPUP_WRONG_NOTE in n), "")
        detail = popup_failure or results[0][1]
        if popup_failure:
            status = "manual"
        prefix = "按 jobid 处理" if jobs else "逐卡处理"
        note = f"{prefix} {len(results)}/{total} 个小任务点" + (f"；{detail}" if detail else "")
        return status, note, ctype

    def _record_chapter(self, ch: course_mod.Chapter, status: str, note: str | None) -> None:
        # 标题不是标识。事件仍按时间追加，汇总按课程序号和章节 ID 取最后一次。
        if not hasattr(self, "_chapter_results"):
            self._chapter_results = {}
        index = getattr(self, "_course_index", 0)
        self._chapter_results[index, str(ch.id)] = {
            "course_index": index, "id": str(ch.id), "title": ch.title,
            "status": status, "note": mask_text(note or ""),
        }
        results = self._chapter_results.values()
        self.done_this_run = [r["title"] for r in results if r["status"] == "done"]
        self.failed_this_run = [r["title"] for r in results
                                if r["status"] in ("manual", "failed", "unknown")]

    def process_chapter(self, ch):
        try:
            return self._process_chapter(ch)
        except _ChapterNavigationError as exc:
            self._last_chapter_note = str(exc)
            self.report.add(ch.title, "章节切换", "manual", self._last_chapter_note)
            self.log.warning(f"  {ch.title}：{self._last_chapter_note}")
            self._record_chapter(ch, "manual", self._last_chapter_note)
            if all(c.id != ch.id for c in self.failed_chapters):
                self.failed_chapters.append(ch)
            return "manual"

    def _process_chapter(self, ch):
        log = self.log
        self._last_chapter_note = ""
        # 每次打开都重新判断；占位状态不跨运行缓存。
        self._placeholder_skip = False
        page, cards = self._open_chapter(ch)
        if getattr(self, "_last_locked", False):
            self._last_chapter_note = "章节未开放（平台限制）"
            ch.hint = course_mod.LOCKED_HINT
            log.info("  结果: skipped | 章节未开放，跳过（非错误）")
            self.report.add(ch.title, f"[未开放] {ch.title[:50]}", "skipped", "章节未开放（平台限制）")
            self.skipped_this_run.append(ch.title)
            return "skipped"
        rate_used = 1.0
        ctype = "unknown"
        status, note = "manual", "未处理"
        # 记录本知识点处理前已做的任务数：结束时若一个任务都没做成，
        # 说明平台不可能“稍后补登记”，没必要干等 3 分钟复核。
        start_tasks = self.task_count

        # 大任务点里若存在 mArg.attachments 小任务点，必须优先按 jobid 逐个处理；
        # 旧版 tab / 多页 / 视频优先分支会抢先打开第一张卡，导致反复播已完成视频。
        handled_by_jobs = False
        # ★ 防止「重复刷视频不做题」：本节是否已在 job 处理后补做过测验。
        #   一旦补做过，就不要再把「小圆仍橙」当成视频没登记去 1x 重播。
        quiz_done_after_jobs = False
        log.info("  [心跳] 检查是否存在小任务点（card_jobs）")
        if cards is not None and course_mod.card_jobs(cards):
            log.info("  [心跳] 进入小任务点处理")
            multi_pre = self._process_attachment_cards(ch, page, cards)
            if multi_pre is not None:
                status, note, ctype = multi_pre
                m = re.search(r"rate=([\d.]+)x", note or "")
                if m:
                    rate_used = float(m.group(1))
            else:
                status, note, ctype = "done", "小任务点全部已完成", "video"
            handled_by_jobs = True

            # ★ 根因修复：card_jobs() 只收 video/audio/document，章节测验/作业
            #   不在 jobid 清单里。若本节「视频 + 章节测验」并存，视频做完小圆仍橙，
            #   旧逻辑会把「未完成」误判为倍速没登记 → 1x 重播视频；而后面的重扫
            #   又明确跳过题目 → 一直刷视频、永远不做测验（用户反馈的现象）。
            #   这里在 job 处理完、小圆仍橙且有答题入口时，主动补做一次测验。
            #   提交被平台拦截过的章节不再重复提交（本 run 内）。
            if (video_mod.POPUP_WRONG_NOTE not in note and self._should_handle("quiz")
                    and str(ch.id) not in self._submit_blocked_ids):
                hint_jobs = self._verify_chapter(ch, rounds=1)
                if isinstance(hint_jobs, int) and hint_jobs > 0:
                    page_q, _ = self._open_chapter(ch)
                    qp = self._try_open_quiz(page_q)
                    if qp is not None:
                        log.info("  小任务点处理后仍有未完成 → 补做章节测验/作业"
                                 "（避免重复刷视频不做题）")
                        self.task_count += 1
                        s_q, n_q = self._handle_quiz(qp, ch)
                        if s_q != "skipped":
                            status, note, ctype = s_q, f"{note}；补做测验：{n_q}", "quiz"
                            quiz_done_after_jobs = True

        # ①-A tab 式任务点（"1学习目标 / 2微课视频 / 3章节测验"）→ 逐个标签处理，按内容分派
        tabs = [] if handled_by_jobs else self._quiz_tabs(page)
        if not handled_by_jobs and tabs:
            kinds = "、".join(f"{t[2]}({t[3]})" for t in tabs)
            log.info(f"  发现 {len(tabs)} 个任务点标签：{kinds}")
            handled = 0
            popup_failure = ""
            page_i = page
            for i in range(len(tabs)):
                page_i, _ = self._open_chapter(ch)      # 每次重开，保证标签状态干净
                tabs_i = self._quiz_tabs(page_i)
                if i >= len(tabs_i):
                    break
                tframe, tel, ttext, tkind = tabs_i[i]
                if tkind == "goal":
                    log.info(f"   [{i + 1}/{len(tabs)}] {ttext} → 学习目标（非任务点），跳过")
                    continue
                log.info(f"   [{i + 1}/{len(tabs)}] {ttext}（{tkind}）→ 点开处理")
                try:
                    # 保留本次点击实际命中的页面，避免随后在旧答题标签页中查找。
                    page_i, _ = self.session.click_capture(page_i, tel, wait_s=6)
                except Exception as exc:  # noqa: BLE001
                    log.warning(f"     点击标签失败: {str(exc)[:60]}")
                page_i.wait_for_timeout(4000)
                if self._chapter_locked(page_i):
                    log.info("     该标签内容暂未开放 → 跳过")
                    continue
                if tkind == "video":
                    st_i, nt_i = self._play_video_here(page_i, ch)
                elif tkind == "quiz":
                    st_i, nt_i = self._handle_quiz(page_i, ch)
                else:
                    st_i, nt_i = self._browse_here(page_i, ch)
                log.info(f"     → {st_i} | {str(nt_i)[:70]}")
                if video_mod.POPUP_WRONG_NOTE in nt_i:
                    popup_failure = nt_i
                    break
                if st_i in ("done", "failed"):
                    handled += 1
                hint_i = self._verify_chapter(ch)
                if isinstance(hint_i, int) and hint_i == 0:
                    break
            status = "done" if handled and not popup_failure else "manual"
            note = popup_failure or f"处理 {handled}/{len(tabs)} 个任务点标签"
            ctype = "quiz"
            page = page_i
            # 测验做完（或本就已完成）但节点仍未完成 → 说明还有视频/文档任务点，补做
            h_after = None if popup_failure else self._verify_chapter(ch)
            if isinstance(h_after, int) and h_after > 0:
                log.info(f"  测验标签处理后仍有 {h_after} 个任务点未完成 → 检查页内视频/文档")
                page_v, cards_v = self._open_chapter(ch)
                if cards_v is not None:
                    t_v = course_mod.card_type(cards_v)
                    if t_v in ("video", "document"):
                        s_v, n_v = self._handle_card(page_v, cards_v, t_v, ch)
                        if s_v != "skipped":
                            ctype, status = t_v, s_v
                            note = f"{note}；另：{n_v}"
                            m_v = re.search(r"rate=([\d.]+)x", n_v or "")
                            if m_v:
                                rate_used = float(m_v.group(1))
                    else:
                        log.info(f"  页内任务点类型为 {t_v}，未做额外处理")
                # 标签/视频都做完仍未绿 → 章节里还有靠「下一节」切换的内容块
                h_tab = self._verify_chapter(ch, rounds=1)
                if isinstance(h_tab, int) and h_tab > 0:
                    log.info(f"  标签页处理后仍有 {h_tab} 个任务点未完成 → 用「下一节」继续剩余内容")
                    page_c, _ = self._open_chapter(ch)
                    if self._continue_next_block(ch, page_c, 3):
                        status, note = "done", f"{note}；已用「下一节」继续后续内容"
        elif not handled_by_jobs and (pm := self._page_tabs(page)) and not tabs:
            # ①-B 章节内多页（页签是纯数字，无"视频/测验"文字）→ 逐页处理
            # 这类章节平台端 totalcount 可能为 2，只做第 1 页会永远停在 1/2
            # 注意：切页后内容帧里可能暂时看不到视频，card_type 会误判成 quiz，
            # 因此这里不靠 card_type，而是「先探视频元素 → 再找答题入口 → 最后按类型兜底」
            log.info(f"  发现 {len(pm)} 个内容页签（纯数字）→ 逐页处理")
            handled = 0
            last = ("manual", "多页均未处理")
            for idx in range(len(pm)):
                p_i, cards_i = self._open_chapter(ch)
                if idx > 0:
                    if self._goto_page(p_i, idx) is None:
                        log.warning(f"   [第 {idx + 1} 页] 切换失败或内容帧未就绪 → 跳过")
                        continue
                    cards_i = course_mod.find_content_frame(p_i)
                if self._chapter_locked(p_i):
                    log.info(f"   [第 {idx + 1} 页] 暂未开放 → 跳过")
                    continue

                # ★ 2026-11-25 修复「视频任务点已显示完成却还重看」：
                #   旧版只要检测到 <video> 元素就无条件播放，完全不看该任务点
                #   是否已完成。用户看到的就是「明明显示已完成，又从头播一遍」，
                #   而且视频占满时间，后面的章节测验一直轮不到。
                #   这里先查卡片式任务点：若有 .ans-attach-ct 且全部带
                #   ans-job-finished，就跳过这一页，直接进下一页（通常是测验）。
                page_done = self._page_media_finished(cards_i)
                if page_done:
                    log.info(f"   [第 {idx + 1}/{len(pm)} 页] 音视频任务点已显示完成 → 跳过，不重看")
                    last = ("done", f"第{idx + 1}页已完成")
                    hint_i = self._verify_chapter(ch, rounds=1)
                    if isinstance(hint_i, int) and hint_i == 0:
                        log.info("     平台已标记完成，后续页签无需处理")
                        break
                    continue
                _, vel = video_mod.find_video_element(p_i, timeout_s=10)
                if vel is not None:
                    log.info(f"   [第 {idx + 1}/{len(pm)} 页] 检测到视频 → 播放")
                    s_i, n_i = self._play_video_here(p_i, ch)
                else:
                    qp_i = self._try_open_quiz(p_i)
                    if qp_i is not None:
                        log.info(f"   [第 {idx + 1}/{len(pm)} 页] 检测到答题入口 → 处理")
                        s_i, n_i = self._handle_quiz(qp_i, ch)
                    elif cards_i is not None:
                        t_i = course_mod.card_type(cards_i)
                        log.info(f"   [第 {idx + 1}/{len(pm)} 页] 无视频/答题入口，类型 {t_i} → 处理")
                        s_i, n_i = self._handle_card(p_i, cards_i, t_i, ch)
                    else:
                        log.info(f"   [第 {idx + 1}/{len(pm)} 页] 未识别到可处理内容 → 跳过")
                        continue
                log.info(f"     → {s_i} | {str(n_i)[:70]}")
                last = (s_i, n_i)
                if video_mod.POPUP_WRONG_NOTE in n_i:
                    break
                if s_i in ("done", "failed"):
                    handled += 1
                # 逐页处理时只做一次快速复核（还有下一页要做，不必每页白等 3 分钟）；
                # 全部页处理完后，外层还会再做一次完整复核。
                hint_i = self._verify_chapter(ch, rounds=1)
                if isinstance(hint_i, int) and hint_i == 0:
                    log.info("     平台已标记完成，后续页签无需处理")
                    break
            status, note = last[0], f"多页处理 {handled}/{len(pm)} 页；{last[1]}"
            ctype = "multi"
        elif (not handled_by_jobs and cards is not None
              and course_mod.card_type(cards) in ("video", "document")):
            # ②-A 视频/文档优先。原实现把「测验入口」排在前面，导致本页面既
            #     有视频又有作业入口时只做了作业、视频永远不播（用户反馈 1.1 导论）。
            ctype = course_mod.card_type(cards)
            status, note = self._handle_card(page, cards, ctype, ch)
            m = re.search(r"rate=([\d.]+)x", note or "")
            if m:
                rate_used = float(m.group(1))
            # 视频看完后，本节若还有测验/作业任务点，补做一次
            # （占位章节直接跳过，不去等那 3 分钟复核）
            h_v = self._verify_chapter(ch, rounds=1) if status != "skipped" else None
            if isinstance(h_v, int) and h_v > 0:
                if self._quiz_entry_candidates(page):
                    log.info(f"  视频完成后仍有 {h_v} 个任务点未完成 → 补做本章节测验/作业")
                    self.humanizer.scroll(page)
                    qpage = self._try_open_quiz(page)
                    if qpage is not None:
                        self.task_count += 1
                        s_q, n_q = self._handle_quiz(qpage, ch)
                        if s_q != "skipped":
                            ctype, status, note = "quiz", s_q, f"{note}；另：{n_q}"
                            quiz_done_after_jobs = True
                    else:
                        note += "；测验入口未打开答题页"
        elif (not handled_by_jobs and
              (self._locate_quiz(page)[0] is not None or self._quiz_entry_candidates(page))):
            # ②-B 页内有测验/作业入口（或答题页已内嵌）→ 逐个候选尝试打开，
            #     点了没反应自动换下一个，不再“点错一次空找两分钟”。
            log.info("  页内有测验/作业入口 → 逐个尝试打开答题页")
            self.humanizer.scroll(page)
            qpage = self._try_open_quiz(page)
            if qpage is None:
                status, note = "manual", "未找到答题入口，请人工打开该章节测验"
            else:
                # 打开了才算真的做了任务；没打开时 task_count 不变，
                # 结尾才会走“快速复核”而不是干等 3 分钟。
                self.task_count += 1
                status, note = self._handle_quiz(qpage, ch)
            ctype = "quiz"
            # 快速判断即可：以前这里用完整 5 轮复核（约 3 分钟），做完题后干等，
            # 用户看到的现象就是「答完题程序不动了」。
            h0 = self._verify_chapter(ch, rounds=1)
            if isinstance(h0, int) and h0 > 0:
                log.info(f"  测验后仍有 {h0} 个任务点未完成 → 用「下一节」继续本章节剩余内容")
                # 「下一节」在知识点页上；quiz 可能是在新标签里答的，重开页面再找按钮
                page_n, _ = self._open_chapter(ch)
                if self._continue_next_block(ch, page_n, 3):
                    status, note = "done", f"{note}；已用「下一节」继续后续内容"
                else:
                    log.info("  「下一节」未带来新内容 → 退回处理页内视频/文档")
                    page2, cards2 = self._open_chapter(ch)
                    if cards2 is not None:
                        t2 = course_mod.card_type(cards2)
                        if t2 in ("video", "document"):
                            s2, n2 = self._handle_card(page2, cards2, t2, ch)
                            if s2 != "skipped":
                                ctype, status, note = t2, s2, f"{note}；另：{n2}"
                                m = re.search(r"rate=([\d.]+)x", n2 or "")
                                if m:
                                    rate_used = float(m.group(1))
        elif not handled_by_jobs and cards is not None:
            multi = self._process_attachment_cards(ch, page, cards)
            if multi is not None:
                status, note, ctype = multi
            else:
                ctype = course_mod.card_type(cards)
                status, note = self._handle_card(page, cards, ctype, ch)
            m = re.search(r"rate=([\d.]+)x", note or "")
            if m:
                rate_used = float(m.group(1))
        elif not handled_by_jobs and self._type_from_title(ch.title) == "quiz":
            ctype = "quiz"
            self.task_count += 1
            self.humanizer.scroll(page)
            status, note = self._handle_quiz(page, ch)
        elif not handled_by_jobs:
            dump = f"{self.cfg.output_dir}/structure_ch{ch.id}.txt"
            course_mod.dump_structure(page, dump, log)
            status, note = "manual", f"未找到任务点容器（结构已导出 {dump}）"

        popup_wrong = video_mod.POPUP_WRONG_NOTE in note
        if popup_wrong:
            self._popup_wrong_ids.add(str(ch.id))
        if status == "skipped":
            # 找不到提交按钮 / 章节无需处理 → 不进入 3 分钟复核，直接进入下一节
            hint = None
            log.info("  跳过平台复核，直接进入下一节")
        elif status == "manual" and (self.task_count == start_tasks or popup_wrong):
            # 本知识点没做成任何任务（题没打开/内容没识别）→ 平台不会“稍后登记”，
            # 只快速复核一次即可；干等 3 分钟就是用户看到的“卡住不动”。
            log.info("  当前任务需要人工处理 → 快速复核")
            hint = self._verify_chapter(ch, rounds=1)
        else:
            hint = self._verify_chapter(ch)
        # 兜底：用了倍速但平台没登记（实测平台按真实时间核验）→ 用 1 倍速重播一次
        # ★ 但如果本节刚补做过测验，剩下未完成的很可能是测验而非视频，
        #   此时重播整段视频纯属浪费（用户反馈的「重复刷视频」），跳过重播。
        if (rate_used > 1.0 and isinstance(hint, int) and hint > 0
                and not quiz_done_after_jobs):
            log.warning(f"  平台未登记倍速播放（rate={rate_used}x）→ 改用 1 倍速重播一次")
            page2, cards2 = self._open_chapter(ch)
            if cards2 is not None and course_mod.card_type(cards2) == "video":
                self.task_count += 1
                # 直播回放必须先重新点 liveHref；直接在知识点页找 <video> 会失败。
                live2 = self._handle_live(page2, ch, force_rate=1.0, scope=cards2)
                if live2 is not None:
                    status2, note2 = live2
                else:
                    status2, note2 = video_mod.play_video(
                        self.session, self.cfg, self.log, page2, self.popup, None,
                        force_rate=1.0, keepalive=self._ensure_session,
                    )
                status, note = status2, f"{note}；1x 重播：{note2}"
                hint = self._verify_chapter(ch)

        # 题目/视频/音频/文章都处理成功后，若小圆仍是橙色，先重扫当前页；
        # 仍有剩余时再找“提交/下一节”入口。manual/failed 不乱点提交。
        if status == "done" and isinstance(hint, int) and hint > 0:
            log.info(f"  内容处理后仍有 {hint} 个任务点未完成 → 重扫当前页剩余任务")
            # ★ allow_quiz=True：这是「内容做完了、小圆仍橙」的场景，剩余任务
            #   很可能就是「2章节测验」这类题目标签。旧版重扫无条件跳过题目 →
            #   白等几分钟再靠「下一节」兜底。这里允许直接点开做。
            r_status, r_note = self._rescan_current_tasks(ch, page, allow_quiz=True)
            if r_status == "done":
                note += f"；重扫处理：{r_note}"
                hint = self._verify_chapter(ch)
            if isinstance(hint, int) and hint > 0:
                log.info(f"  重扫后仍有 {hint} 个任务点未完成 → 查找“提交/下一节/继续”入口")
                # page 可能停在答完题的旧标签页上；重开知识点页再找「下一节」
                page_c, _ = self._open_chapter(ch)
                if self._continue_next_block(ch, page_c, 3):
                    note += "；已尝试提交/下一节推进"
                    hint = self._verify_chapter(ch)

        return self._finish_chapter(ch, ctype, hint, _review_chapter(status, note, hint))

    def _finish_chapter(self, ch: course_mod.Chapter, ctype: str, hint: int | None,
                        review: _ChapterReview) -> str:
        """应用一次复核。先更新本轮结果和报告，再刷新进度与外层门控所用的提示。"""
        log = self.log
        status, note = review.status, review.note
        if hint == course_mod.LOCKED_HINT:
            ch.hint = course_mod.LOCKED_HINT
        if review.unconfirmed:
            self._unconfirmed.add(str(ch.id))
            self.failed_chapters = [c for c in self.failed_chapters if c.id != ch.id]
        if hint is not None:
            self._unconfirmed.discard(str(ch.id))
        unconfirmed = str(ch.id) in self._unconfirmed
        self._record_chapter(ch, "unknown" if unconfirmed else status, note)
        self._last_chapter_note = note
        self.report.add(ch.title, f"[{TYPE_LABEL.get(ctype, ctype)}] {ch.title[:50]}", status, note)
        log.info(f"  结果: {status} | {note}")
        # 占位章节（敬请期待/即将上线等）允许本轮跳过，但不持久缓存；下次仍会重开探测。
        self._placeholder_skip = bool(status == "skipped" and self._is_placeholder_note(note))
        # 明确区分"处理过了"和"平台已登记完成"，并刷新平台口径进度
        if status == "done":
            log.info("  ✔ 本知识点已完成（平台已登记）")
            self.failed_chapters = [c for c in self.failed_chapters if c.id != ch.id]
        elif unconfirmed:
            log.warning("  本知识点平台结果未确认，保留人工核对记录")
        elif status in ("failed", "manual"):
            if all(c.id != ch.id for c in self.failed_chapters):
                self.failed_chapters.append(ch)      # 进入重试队列，不会直接跳过
            label = "需人工" if status == "manual" else "未通过复核"
            log.info(f"  ✘ 本知识点{label}：{note[:80]}")
            if str(ch.id) in self._popup_wrong_ids or str(ch.id) in self._submit_blocked_ids:
                log.info("     → 本轮等待人工核对")
            else:
                log.info("     → 已加入重试队列，本轮末尾会再试一次")
        self._refresh_platform_progress(self._chapters_cache or [ch], quiet=False)
        if hint is not None or unconfirmed:
            ch.hint = hint  # 本次复核优先，避免旧提示在外层生成矛盾的门控记录。
        return status

    @staticmethod
    def _type_from_title(title):
        t = title or ""
        if any(k in t for k in ("测验", "测试", "作业", "考试")):
            return "quiz"
        return "unknown"

    def _limit_reached(self):
        """安全限制：任务点数量上限 / 单次运行时长上限。"""
        cfg = self.cfg
        mx = int(cfg.safety.max_tasks_per_run or 0)
        if mx and self.task_count >= mx:
            self.stop_reason = f"已达单次任务点数上限 {mx}"
            return True
        limit_min = float(cfg.safety.max_runtime_min or 0)
        if limit_min and (time.time() - self.start_ts) / 60.0 >= limit_min:
            self.stop_reason = f"已达单次运行时长上限 {limit_min:.0f} 分钟"
            return True
        return False

    # 占位提示关键词：内容帧只有这类文字，说明任务点还没放内容
    PLACEHOLDER_KW = ("敬请期待", "即将上线", "即将推送", "暂未开放",
                      "尚未开始", "待上传", "正在准备", "稍后开放")

    @classmethod
    def _is_placeholder_note(cls, note):
        """结果说明是否为“敬请期待/即将上线”类占位页。"""
        text = str(note or "")
        return any(k in text for k in cls.PLACEHOLDER_KW)

    def _placeholder_note(self, cards):
        """任务点若是「敬请期待」类占位页，返回提示文字；否则返回 None。

        实测：「2.1 专题讲座直播」内容帧只有一句
        「讲座直播将于9月和10月推送，敬请期待，支持回看。」——没有视频/文档/测验，
        但平台照样算 1 个任务点，程序会白播 + 白等 3 分钟复核，永远完不成。
        注意：占位页的 iframe 本身就是 modules/live，所以 live 不能当「有实质内容」的证据。
        """
        try:
            text = (cards.evaluate(
                "() => (document.body ? document.body.innerText : '')") or "").strip()
            html = (cards.evaluate(
                "() => (document.body ? document.body.innerHTML : '')") or "").lower()
        except Exception:  # noqa: BLE001
            return None
        if not text or len(text) > 200:
            return None
        # 有真正能学的东西就不算占位（live 除外，见上）
        for k in ("<video", "modules/video", "modules/document", "modules/audio",
                  "dohomework", "insertwork", "insertdoc"):
            if k in html:
                return None
        for kw in self.PLACEHOLDER_KW:
            if kw in text:
                return text[:70]
        if len(text) < 40:
            return text[:70] or "(空白页)"
        return None

    @staticmethod
    def _frame_subtree(frame):
        """某个内容帧及其所有子帧（不含页面上的其它章节残留帧）。"""
        out = [frame]
        stack = list(getattr(frame, "child_frames", []) or [])
        while stack:
            cur = stack.pop()
            out.append(cur)
            stack.extend(getattr(cur, "child_frames", []) or [])
        return out

    def _find_live_entry(self, page, scope=None):
        """找直播/回放入口（modules/live 里的 a.liveHref）。

        scope 给定时只在这个内容帧及其子帧里找：切章后旧直播 iframe 可能残留在
        页面上，全页扫描会把别的知识点的直播错算到当前任务点（实测「21.1 阅读」
        被误当成直播，真正的阅读任务反而没做）。
        """
        frames = self._frame_subtree(scope) if scope is not None else course_mod.all_frames(page)
        for f in frames:
            try:
                if "modules/live" not in (f.url or "").lower():
                    continue
                el = f.query_selector("a.liveHref")
                if el is not None and el.is_visible():
                    return f, el
            except Exception:  # noqa: BLE001
                continue
        return None

    def _handle_live(self, page, ch, force_rate=None, scope=None):
        """点进直播卡片，进入回放页后按视频播放。

        实测学习通直播卡片是 `a.liveHref[href="javascript:void(0)"]`：真正的
        回放地址要等卡片脚本请求完 `/ananas/live/liveinfo` 后现场拼出来，再写进
        隐藏的 `#openUrl` 并模拟点击开新标签。所以这里不能只看 a 标签的 href，
        也不能只靠拟人化鼠标坐标点击（卡片在 iframe 里、可能在视口外，坐标点空
        就会“点了没反应”，日志里表现为「点了直播入口，但没有捕获到直播标签页」）。
        """
        log = self.log
        entry = self._find_live_entry(page, scope)
        if entry is None:
            return None
        f, el = entry
        try:
            title = (el.inner_text() or "").strip().replace("\n", " ")[:50]
        except Exception:  # noqa: BLE001
            title = "直播"
        log.info(f"  发现直播/回放入口：{title} → 点进去")
        completion_hint = video_mod.detect_completion_ratio(page, default=None)
        if completion_hint is not None:
            log.info(f"  直播完成线：{completion_hint:.0%}")
        else:
            log.info("  直播卡片未写明确完成线 → 由播放器页再检测（找不到则按 100%）")
        # 卡片文案由 liveinfo 回调写入；文案没出来说明点击事件还没绑上。
        for _ in range(20):
            try:
                ready = bool(f.evaluate(
                    "() => { const t = document.querySelector('.live-tit');"
                    " const s = document.querySelector('.liveStatus');"
                    " return !!((t && t.innerText.trim()) || (s && s.innerText.trim())); }"
                ))
            except Exception:  # noqa: BLE001
                ready = False
            if ready:
                break
            page.wait_for_timeout(500)
        # 记下回放链接：点击有时打不开新标签，直接导航比反复点击更可靠。
        live_href = ""
        try:
            live_href = (el.get_attribute("href") or "").strip()
        except Exception:  # noqa: BLE001
            live_href = ""
        if not live_href.lower().startswith("http"):
            live_href = ""
        # 把卡片和它所在的 iframe 都滚进视口，坐标点击才不会点到空气。
        try:
            el.scroll_into_view_if_needed(timeout=3000)
        except Exception:  # noqa: BLE001
            pass
        try:
            f.frame_element().scroll_into_view_if_needed(timeout=3000)
        except Exception:  # noqa: BLE001
            pass
        try:
            before_pages = {id(p) for p in self.session.context.pages}
        except Exception:  # noqa: BLE001
            before_pages = set()
        target = page
        try:
            # 先走 Playwright 原生点击：自动滚入视口并做命中校验
            el.click(timeout=8000)
        except Exception as exc:  # noqa: BLE001
            log.debug(f"  直播入口原生点击失败（改用拟人点击）: {str(exc)[:80]}")
            target, _ = self.session.click_capture(page, el, wait_s=12)
        # click_capture 有时会把新标签页当作“原页面”返回；这里按 URL/新页显式定位。
        live_page = None
        for _ in range(12):
            try:
                pages = [p for p in self.session.context.pages if not p.is_closed()]
            except Exception:  # noqa: BLE001
                pages = []
            for p in pages:
                try:
                    u = (p.url or "").lower()
                except Exception:  # noqa: BLE001
                    continue
                if "zhibo.chaoxing.com" in u or "live.chaoxing.com" in u:
                    live_page = p
                    break
                if id(p) not in before_pages and "passport" not in u:
                    live_page = p
            if live_page is not None:
                break
            page.wait_for_timeout(500)
        if live_page is None and any(
                k in (target.url or "").lower()
                for k in ("zhibo.chaoxing.com", "live.chaoxing.com")):
            live_page = target
        if live_page is None:
            # 卡片脚本点击后会把拼好的回放地址写进隐藏的 #openUrl；
            # 即使新标签被拦，这个地址仍然可以直接导航过去。
            try:
                open_href = (f.evaluate(
                    "() => { const o = document.querySelector('#openUrl');"
                    " return o ? (o.getAttribute('href') || '') : ''; }") or "").strip()
            except Exception:  # noqa: BLE001
                open_href = ""
            if open_href.lower().startswith("http"):
                log.info("  卡片已生成回放地址（#openUrl）→ 直接打开")
                live_href = live_href or open_href
        if live_page is None and live_href:
            # 兜底：点击可能被拦或复用旧标签，直接新开一页导航到回放地址。
            try:
                np = self.session.context.new_page()
                np.goto(live_href, wait_until="domcontentloaded", timeout=45000)
                live_page = np
                log.info("  点击未捕获新标签页 → 已直接打开回放链接")
            except Exception as exc:  # noqa: BLE001
                log.warning(f"  直接打开回放链接失败: {str(exc)[:80]}")
        if live_page is None:
            log.warning("  点了直播入口，但没有捕获到直播标签页 → 转人工")
            return "manual", "直播入口已点击，但未打开直播页"
        try:
            live_page.bring_to_front()
        except Exception:  # noqa: BLE001
            pass
        live_page.wait_for_timeout(6000)
        self.popup.tick(live_page)
        try:
            log.info(f"  直播页已打开: {live_page.url[:100]}")
            page_url = (live_page.url or "").lower()
            is_replay = any(k in page_url for k in
                            ("zhibo.chaoxing.com", "live.chaoxing.com"))
            if is_replay:
                # 平台对直播/回放按“累计观看时长”核验，3x 不计数，
                # 播放器进度被拖到 90% 也不算完成 → 必须 1x 真实播满。
                if force_rate is None or force_rate > 1.0:
                    log.info("  直播回放按累计观看时长核验 → 本次强制 1 倍速真实播放")
                    force_rate = 1.0
            status, note = video_mod.play_video(
                self.session, self.cfg, log, live_page, self.popup, None,
                force_rate=force_rate, keepalive=self._ensure_session,
                completion_ratio=completion_hint,
                require_real_watch=is_replay,
            )
            return status, f"直播回放：{note}"
        finally:
            # 只关闭本次新开的直播页，不关主学习页。
            if id(live_page) not in before_pages:
                self.session.close_page(live_page)

    # 阅读任务卡片的入口文案（实测 insertreadV2 显示的是「去阅读」）
    JS_READER_ENTRY = r"""
    () => {
      const score = (t) => {
        if (t === '去阅读') return 0;
        if (/去阅读|开始阅读|继续阅读|立即阅读/.test(t)) return 1;
        return /阅读/.test(t) ? 2 : 9;
      };
      const out = [];
      document.querySelectorAll('a,button,span,div,em,i,p,[onclick]').forEach(el => {
        const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
        const s = score(t);
        if (!t || t.length > 16 || s > 2) return;
        const r = el.getBoundingClientRect();
        if (r.width < 4 || r.height < 4) return;
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return;
        const btn = el.closest('a,button,[onclick],[role="button"],[class*="btn"],[class*="Btn"]');
        // 只写「阅读」两个字的普通文本不算按钮，必须有可点击祖先才收
        if (s === 2 && !btn) return;
        const target = btn || el;
        if (!out.includes(target)) out.push(target);
      });
      out.sort((a, b) => score((a.innerText || '').trim()) - score((b.innerText || '').trim())
        || (a.innerText || '').length - (b.innerText || '').length);
      return out.slice(0, 5);
    }
    """

    def _find_reader_entry(self, cards):
        """找阅读任务卡片的入口（实测文案是「去阅读」）。

        旧实现要求 iframe 地址含 insertread，但阅读卡的入口就渲染在
        knowledge/cards 或其子帧里，按模块名找会全部落空；改为按文案找。
        """
        if cards is None:
            return None
        for f in self._frame_subtree(cards):
            try:
                arr = f.evaluate_handle(self.JS_READER_ENTRY)
                count = int(arr.evaluate("a => a.length") or 0)
            except Exception:  # noqa: BLE001
                continue
            for i in range(count):
                try:
                    el = arr.evaluate_handle("(a, i) => a[i]", i).as_element()
                except Exception:  # noqa: BLE001
                    el = None
                if el is None:
                    continue
                try:
                    if el.is_visible():
                        return f, el
                except Exception:  # noqa: BLE001
                    continue
        return None

    def _handle_reader(self, page, cards, ch):
        """点开 insertreadV2 阅读器并浏览；不是阅读卡则返回 None。

        实测「21.1 阅读」：卡片 iframe 只放了一张封面，旧逻辑把它当普通文档，
        对主页面滚 4 下就报 done，平台一个任务点都没登记（永远 1 个未完成）。
        """
        entry = self._find_reader_entry(cards)
        if entry is None:
            return None
        f, el = entry
        log = self.log
        try:
            title = (el.inner_text() or "").strip().replace("\n", " ")[:40] or "阅读"
        except Exception:  # noqa: BLE001
            title = "阅读"
        log.info(f"  发现阅读任务入口：{title} → 打开阅读器")
        try:
            el.scroll_into_view_if_needed(timeout=3000)
        except Exception:  # noqa: BLE001
            pass
        try:
            f.frame_element().scroll_into_view_if_needed(timeout=3000)
        except Exception:  # noqa: BLE001
            pass
        try:
            before_pages = {id(p) for p in self.session.context.pages}
        except Exception:  # noqa: BLE001
            before_pages = set()
        try:
            el.click(timeout=8000)
        except Exception as exc:  # noqa: BLE001
            log.debug(f"  阅读入口原生点击失败（改用拟人点击）: {str(exc)[:80]}")
            self.session.click_capture(page, el, wait_s=10)
        reader = None
        for _ in range(12):
            try:
                pages = [p for p in self.session.context.pages if not p.is_closed()]
            except Exception:  # noqa: BLE001
                pages = []
            for p in pages:
                if id(p) in before_pages:
                    continue
                try:
                    u = (p.url or "").lower()
                except Exception:  # noqa: BLE001
                    continue
                if "passport" in u:
                    continue
                reader = p
                break
            if reader is not None:
                break
            page.wait_for_timeout(500)
        if reader is None:
            # 同页内嵌阅读器：翻页器出现在某个 iframe 里才算真的打开了
            page.wait_for_timeout(1500)
            try:
                st = document_mod.doc_state(page)
            except Exception:  # noqa: BLE001
                st = {}
            if st.get("total") or st.get("cur"):
                reader = page
        if reader is None:
            log.warning("  点了阅读入口但没有打开阅读器 → 回退为卡片滚动")
            return None
        try:
            reader.bring_to_front()
        except Exception:  # noqa: BLE001
            pass
        reader.wait_for_timeout(3000)
        self.popup.tick(reader)
        try:
            log.info(f"  阅读器已打开: {(reader.url or '')[:100]}")
            status, note = document_mod.browse_document(
                self.session, self.cfg, log, reader, self.popup, None)
            return status, f"阅读器：{note}"
        finally:
            if id(reader) not in before_pages:
                self.session.close_page(reader)

    def _handle_card(self, page, cards, ctype, ch):
        log, cfg = self.log, self.cfg
        if not self._should_handle(ctype):
            return "skipped", f"被 --only={self.args.only} 过滤"
        self.task_count += 1
        # 直播模块外层可能写着“敬请期待”，但内层仍有可回放入口；
        # 必须先点 liveHref，不能直接按占位页跳过。
        # scope=cards：只认当前内容帧里的直播，避免把残留的别章直播算进来。
        live_result = self._handle_live(page, ch, scope=cards)
        if live_result is not None:
            return live_result
        ph = self._placeholder_note(cards)
        if ph:
            log.info(f"  本章节暂无内容（{ph}）→ 跳过，不计失败")
            return "skipped", f"页面只有提示：{ph}"
        if not self._ensure_session("任务点"):
            return "manual", "任务点处理前检测到掉线且未能恢复"
        # 拟人化：处理任务点前随机滚动页面
        self.humanizer.scroll(page)
        try:
            if ctype in ("video", "audio"):
                play_page = page
                if course_mod.chapter_id_from_url(getattr(cards, "url", "")) == str(ch.id):
                    play_page = _FrameScope(page, cards, self._frame_subtree(cards))
                return video_mod.play_video(
                    self.session, cfg, log, play_page, self.popup, None,
                    keepalive=self._ensure_session,
                )
            if ctype == "document":
                read_result = self._handle_reader(page, cards, ch)
                if read_result is not None:
                    return read_result
                return document_mod.browse_document(self.session, cfg, log, page, self.popup, None)
            if ctype == "quiz":
                return self._handle_quiz(page, ch)
            return "manual", "无法识别任务点类型（结构可能更新）"
        except TimeoutError as exc:
            return "manual", str(exc)[:100]
        except RiskControlStop:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("任务点处理异常")
            return "failed", f"异常: {str(exc)[:100]}"

    def _quiz_frame(self, page):
        """定位真正的答题帧：优先 work/doHomeWorkNew，其次是 modules/work 包装帧。"""
        wrapper = None
        for f in course_mod.all_frames(page):
            try:
                url = (f.url or "").lower()
            except Exception:  # noqa: BLE001
                continue
            # doHomeWorkNew 之外，还有 insertwork / addStudentWork 等内嵌形态；
            # 不匹配 work/list（作业列表页，没有题目可做）
            if ("dohomework" in url or "insertwork" in url
                    or "studentwork" in url or "addstudentwork" in url):
                return f
            if wrapper is None and "modules/work" in url:
                wrapper = f
        return wrapper

    def _quiz_pages(self, page, candidate_pages=None):
        """当前页 + 本次处理期间新开的页面；默认不扫描历史答题标签页。"""
        out = [page]
        for p in candidate_pages or []:
            if p not in out:
                out.append(p)
        return out

    def _locate_quiz(self, page, candidate_pages=None):
        """在当前页和指定新页面里找答题帧，避免命中上一份测验的旧标签页。"""
        for p in self._quiz_pages(page, candidate_pages):
            qf = self._quiz_frame(p)
            if qf is not None:
                return p, qf
        return None, None

    @staticmethod
    def _is_unfinished_note(note):
        """测验提交被拦截/未作答类结果，触发“重扫剩余任务，不重复提交”。"""
        text = str(note or "")
        return any(k in text for k in ("未作答", "尚未作答", "提交被拦截", "提交状态未确认", "未完成"))

    def _run_quiz(self, page, ch):
        """测验统一入口：提交被拦截时先重扫当前页其它任务，但绝不重复提交。"""
        if str(ch.id) in self._submit_blocked_ids:
            return "failed", "本轮作答或提交状态未确认，已停止自动提交"
        status, note = quiz_mod.run_quiz(
            self.session, self.cfg, self.log, page, self.popup,
            self.bank, self.online, self.humanizer,
        )
        if status in ("manual", "failed") and self._is_unfinished_note(note):
            self._submit_blocked_ids.add(str(ch.id))
            self.log.info("  检测到未完成提示 → 重扫当前页，寻找其它未完成任务（本 run 不再自动重提）")
            r_status, r_note = self._rescan_current_tasks(ch, page)
            if r_status == "done":
                note = f"{note}；重扫处理：{r_note}"
        return status, note

    def _rescan_current_tasks(self, ch, page, allow_quiz=False):
        """重扫当前章节的剩余任务点。

        allow_quiz=False（提交被拦截后调用）：只处理视频/音频/文档，跳过题目，
          避免平台拦「仍有未作答」时重复交白卷。
        allow_quiz=True（内容做完、小圆仍橙时调用）：题目标签（如「2章节测验」）
          很可能就是唯一没做的任务点，应当点开做，而不是跳过再绕「下一节」。
        """
        log = self.log
        log.info("  重扫当前页：检查视频/音频/文档是否仍未完成"
                 + ("；题目标签本轮可处理" if allow_quiz else "；题目项本轮跳过提交"))
        done, tried = [], []

        # ① 标签式任务点：逐个打开；题目标签按 allow_quiz 决定跳过还是做
        tabs = self._quiz_tabs(page)
        if tabs:
            for i in range(len(tabs)):
                page_i, _ = self._open_chapter(ch)
                tabs_i = self._quiz_tabs(page_i)
                if i >= len(tabs_i):
                    break
                tframe, tel, ttext, tkind = tabs_i[i]
                if tkind == "quiz":
                    if not allow_quiz:
                        log.info(f"   重扫跳过题目标签：{ttext}（不重复提交）")
                        continue
                    # 提交被拦截过的章节不重复做，防止再交一次白卷
                    if str(ch.id) in self._submit_blocked_ids:
                        log.info(f"   重扫跳过题目标签：{ttext}（本章提交已被拦截）")
                        continue
                    # ★ 直接点「2章节测验」这类标签 → 打开答题页做题
                    log.info(f"   重扫点开题目标签：{ttext}（小圆仍橙，补做测验）")
                    try:
                        page_i, _ = self.session.click_capture(page_i, tel, wait_s=6)
                    except Exception as exc:  # noqa: BLE001
                        log.warning(f"     点击测验标签失败: {str(exc)[:60]}")
                        continue
                    page_i.wait_for_timeout(3500)
                    qp = self._try_open_quiz(page_i)
                    if qp is None:
                        log.info("     标签点开后未见答题页 → 继续下一标签")
                        continue
                    self.task_count += 1
                    s, n = self._handle_quiz(qp, ch)
                    log.info(f"     重扫测验结果: {s} | {str(n)[:70]}")
                    tried.append(ttext)
                    if s == "done":
                        done.append(ttext)
                    if self._verify_chapter(ch, rounds=1) == 0:
                        return "done", "已全部完成"
                    continue
                if tkind == "goal":
                    continue
                log.info(f"   重扫处理：{ttext}（{tkind}）")
                try:
                    page_i, _ = self.session.click_capture(page_i, tel, wait_s=6)
                except Exception as exc:  # noqa: BLE001
                    log.warning(f"     点击标签失败: {str(exc)[:60]}")
                page_i.wait_for_timeout(3000)
                if tkind == "video":
                    s, n = self._play_video_here(page_i, ch)
                else:
                    s, n = self._browse_here(page_i, ch)
                log.info(f"     重扫结果: {s} | {str(n)[:70]}")
                tried.append(ttext)
                if s == "done":
                    done.append(ttext)
                if self._verify_chapter(ch, rounds=1) == 0:
                    return "done", "已全部完成"

        # ② 多页任务点：逐页检查，题目页跳过
        if not tried:
            pm = self._page_tabs(page)
            if pm:
                for idx in range(len(pm)):
                    p_i, cards_i = self._open_chapter(ch)
                    if idx > 0:
                        if self._goto_page(p_i, idx) is None:
                            continue
                        cards_i = course_mod.find_content_frame(p_i)
                    _, vel = video_mod.find_video_element(p_i, timeout_s=5)
                    if vel is not None:
                        s, n = self._play_video_here(p_i, ch)
                    elif cards_i is not None:
                        t_i = course_mod.card_type(cards_i)
                        if t_i == "quiz":
                            if not allow_quiz or str(ch.id) in self._submit_blocked_ids:
                                log.info(f"   重扫跳过第 {idx + 1} 页题目（不重复提交）")
                                continue
                            # ★ 小圆仍橙且本章没被拦截 → 这一页就是没做的测验，点开做
                            log.info(f"   重扫点开第 {idx + 1} 页题目（补做测验）")
                            qp = self._try_open_quiz(p_i)
                            if qp is None:
                                continue
                            self.task_count += 1
                            s, n = self._handle_quiz(qp, ch)
                            log.info(f"   重扫第 {idx + 1} 页测验结果: {s} | {str(n)[:70]}")
                            tried.append(f"第{idx + 1}页")
                            if s == "done":
                                done.append(f"第{idx + 1}页")
                            if self._verify_chapter(ch, rounds=1) == 0:
                                return "done", "已全部完成"
                            continue
                        if t_i not in ("video", "audio", "document", "read"):
                            continue
                        s, n = self._handle_card(p_i, cards_i, t_i, ch)
                    else:
                        continue
                    log.info(f"   重扫第 {idx + 1}/{len(pm)} 页结果: {s} | {str(n)[:70]}")
                    tried.append(f"第{idx + 1}页")
                    if s == "done":
                        done.append(f"第{idx + 1}页")
                    if self._verify_chapter(ch, rounds=1) == 0:
                        return "done", "已全部完成"

        # ③ 单内容帧：按 allow_quiz 决定题目碰不碰，其它内容处理一次
        if not tried:
            cards = course_mod.find_content_frame(page)
            if cards is not None:
                ctype = course_mod.card_type(cards)
                if ctype == "quiz":
                    if not allow_quiz or str(ch.id) in self._submit_blocked_ids:
                        log.info("   当前内容帧是题目 → 不重复提交，保持人工")
                    else:
                        log.info("   当前内容帧是题目 → 小圆仍橙，补做测验")
                        qp = self._try_open_quiz(page)
                        if qp is not None:
                            self.task_count += 1
                            s, n = self._handle_quiz(qp, ch)
                            log.info(f"   重扫测验结果: {s} | {str(n)[:70]}")
                            tried.append("测验")
                            if s == "done":
                                done.append("测验")
                elif ctype in ("video", "audio", "document", "read"):
                    s, n = self._handle_card(page, cards, ctype, ch)
                    log.info(f"   重扫结果: {s} | {str(n)[:70]}")
                    tried.append(TYPE_LABEL.get(ctype, ctype))
                    if s == "done":
                        done.append(TYPE_LABEL.get(ctype, ctype))

        if done:
            return "done", "、".join(done)
        return "manual", ("重扫完成：未发现可处理的剩余任务"
                          if allow_quiz else
                          "重扫完成：未发现可自动处理的非题目任务；题目项保持人工")

    def _handle_quiz(self, page, ch):
        if not self._should_handle("quiz"):
            return "skipped", f"被 --only={self.args.only} 过滤"
        # 进入本函数前打开的标签页都视为历史页；只允许当前目标页和随后新开的页面。
        try:
            initial_pages = list(self.session.context.pages)
        except Exception:  # noqa: BLE001
            initial_pages = [page]
        # 1) 答题页往往已自动在某个 frame/标签页里打开（work/doHomeWorkNew）
        for attempt in range(4):
            try:
                new_pages = [p for p in self.session.context.pages if p not in initial_pages]
            except Exception:  # noqa: BLE001
                new_pages = []
            host, qf = self._locate_quiz(page, new_pages)
            if host is not None and host is not page:
                page = host          # 答题页在新标签 → 切过去
            if qf is not None:
                ready = False
                for _ in range(3):
                    try:
                        if qf.query_selector(
                            "div.TiMu, div.newTiMu, div.singleQuesId, [class*='num_option'], "
                            "input[type=radio], input[type=checkbox], textarea"
                        ):
                            ready = True
                            break
                    except Exception:  # noqa: BLE001
                        break
                    page.wait_for_timeout(2000)
                if ready:
                    self.log.info(f"  答题页已就绪（{qf.url[:70]}），开始处理")
                    return self._run_quiz(
                        qf, ch,
                    )
            if attempt and attempt % 4 == 0:
                urls = []
                for p in self._quiz_pages(page):
                    try:
                        urls.append((p.url or "")[:60])
                    except Exception:  # noqa: BLE001
                        urls.append("?")
                self.log.info(f"  等待答题页加载…（第 {attempt} 次，标签页: {urls}）")
            page.wait_for_timeout(2500)
        # 2) 兜底：找答题入口按钮
        for frame in course_mod.all_frames(page):
            for sel in ['a:has-text("开始答题")', 'a:has-text("去答题")', 'a:has-text("答题")',
                        'button:has-text("开始答题")', 'a[href*="/work/"]', 'a:has-text("章节测验")']:
                try:
                    el = frame.query_selector(sel)
                    if el is not None and el.is_visible():
                        target, _ = self.session.click_capture(page, el, wait_s=12)
                        target.wait_for_timeout(3500)
                        self.popup.tick(target)
                        return self._run_quiz(
                            target, ch,
                        )
                except RiskControlStop:
                    raise
                except Exception:  # noqa: BLE001
                    continue
        return "manual", "未找到答题入口，请人工打开该章节测验"

    def _wait_keeping_alive(self, seconds):
        """等待期间保持页面活跃。

        平台按心跳累计观看时长、并按会话状态登记任务点；页面长时间无人操作时
        上报容易缺漏（实测纯视频章节播完后 40 秒内仍显示未完成）。
        这里用鼠标微动 + 轻微滚动模拟"人还在看"，且滚动幅度很小，不会把视频拖离可视区。
        """
        page = self.session.page
        end = time.time() + max(1, seconds)
        i = 0
        while time.time() < end:
            remain = end - time.time()
            time.sleep(max(1.0, min(6.0, remain)))
            i += 1
            try:
                box = page.viewport_size or {"width": 1280, "height": 720}
                page.mouse.move(
                    140 + (i * 89) % max(1, box["width"] - 280),
                    140 + (i * 57) % max(1, box["height"] - 280),
                    steps=8,
                )
            except Exception:  # noqa: BLE001
                pass
            try:
                page.evaluate("(d) => window.scrollBy(0, d)", 5 if i % 2 else -5)
            except Exception:  # noqa: BLE001
                pass

    # 小圆状态复核：先看章节树的小圆，再用接口兜底；避免固定干等导致“卡住”。
    STATE_WAIT_S = 180
    STATE_POLL_S = 3.0

    def _verify_chapter(self, ch, rounds=5):
        """复核小圆/平台状态：0=绿色已完成；-1=橙色 0（点进去并点「下一节」）；>0=仍橙色；None=无法判定。

        rounds=1 用于多页/多标签的快速检查；外层完整复核默认最多等 180 秒。
        状态出现即返回，不再按固定 15/25/60/90 秒干等。
        """
        wait_s = {1: 20}.get(int(rounds), self.STATE_WAIT_S)
        deadline = time.time() + max(1.0, wait_s)
        last_hint = None
        page = self._tree_page()
        next_api = 0.0
        while True:
            self.session.keep_alive()
            # 1) 用户要求的权威信号：任务点前的小圆
            try:
                dom = course_mod.chapter_state(page, ch.id)
            except Exception:  # noqa: BLE001
                dom = None
            if dom is not None:
                course_mod.update_chapter_hint(ch.id, dom)
                if dom == 0:
                    return 0
                if dom == -1:
                    return -1
                if dom == course_mod.LOCKED_HINT:
                    return course_mod.LOCKED_HINT
                last_hint = max(int(dom), 0)
            # 2) 平台接口兜底（不覆盖小圆已给出的绿色/橙色 0）
            if time.time() >= next_api:
                try:
                    st = course_mod.chapter_status(self.session, self.course, [ch.id], self.log)
                except Exception:  # noqa: BLE001
                    st = {}
                v = (st or {}).get(ch.id)
                if v:
                    total = int(v.get("total", 0) or 0)
                    unfinish = int(v.get("unfinish", 0) or 0)
                    if total == 0 and unfinish == 0:
                        course_mod.update_chapter_hint(ch.id, -1)
                        return -1
                    if unfinish == 0:
                        course_mod.update_chapter_hint(ch.id, 0)
                        return 0
                    last_hint = max(unfinish, 0)
                next_api = time.time() + 12.0
            if time.time() >= deadline:
                return last_hint
            time.sleep(min(self.STATE_POLL_S, max(0.2, deadline - time.time())))

    # ---------------- 任务中心（教学任务，顺序解锁） ----------------
    def process_task_center(self):
        log, cfg = self.log, self.cfg
        page = self.session.page
        entry = None
        for sel in ['text=任务中心', 'text=教学任务', 'a:has-text("任务中心")', '[class*="taskCenter"]']:
            try:
                el = page.query_selector(sel)
                if el is not None and el.is_visible():
                    entry = el
                    break
            except Exception:  # noqa: BLE001
                continue
        if entry is None:
            log.info("未发现「任务中心/教学任务」入口（本课程可能只有章节任务点）")
            return
        target, _ = self.session.click_capture(page, entry, wait_s=12)
        target.wait_for_timeout(3500)
        self.popup.tick(target)
        center_url = target.url
        log.info(f"进入任务中心: {center_url[:80]}")

        max_rounds = 200
        last_card_key = ""
        same_card_count = 0
        for rnd in range(1, max_rounds + 1):
            self.popup.tick(target)
            self.session.keep_alive()
            card = self._first_actionable_card(target)
            if card is None:
                log.info("任务中心：未发现更多可继续的任务点")
                break
            title = self._card_title(card)
            ptype = course_mod.guess_type(title)
            card_key = f"{ptype}:{title}"
            if card_key == last_card_key:
                same_card_count += 1
                if same_card_count > 1:
                    log.warning("  同一任务复查后仍未从可执行列表移除 → 停止任务中心，避免死循环")
                    break
                log.info("  平台尚未移除上一任务，等待 5 秒后复查一次")
                target.wait_for_timeout(5000)
            else:
                same_card_count = 0
            last_card_key = card_key
            log.info(f"  [第{rnd}轮] 任务点: {title[:50]} (推断类型 {ptype})")
            task_page, is_new = self.session.click_capture(target, card, wait_s=12)
            task_page.wait_for_timeout(3000)
            self.popup.tick(task_page)
            try:
                if not self._should_handle(ptype):
                    status, note = "skipped", f"被 --only={self.args.only} 过滤"
                elif ptype == "video":
                    status, note = video_mod.play_video(
                        self.session, cfg, log, task_page, self.popup, None,
                        keepalive=self._ensure_session,
                    )
                elif ptype in ("document", "read"):
                    status, note = document_mod.browse_document(self.session, cfg, log, task_page, self.popup, None)
                elif ptype == "quiz":
                    status, note = quiz_mod.run_quiz(self.session, cfg, log, task_page, self.popup, self.bank)
                else:
                    status, note = "manual", "未能判断任务点类型，请人工处理"
            except RiskControlStop:
                raise
            except Exception as exc:  # noqa: BLE001
                status, note = "failed", f"异常: {str(exc)[:100]}"
            self.report.add("任务中心", f"[{TYPE_LABEL.get(ptype, ptype)}] {title[:50]}", status, note)
            log.info(f"     结果: {status} | {note}")
            if is_new:
                self.session.close_page(task_page)
            if status in ("failed", "manual", "skipped"):
                log.warning("  当前任务未完成/未处理 → 停止任务中心，不重复点击同一卡片")
                break
            # 回到任务中心重新扫描（平台按顺序解锁）
            try:
                target.goto(center_url, wait_until="domcontentloaded")
                target.wait_for_timeout(2500)
            except Exception:  # noqa: BLE001
                break

    def _first_actionable_card(self, page):
        for sel in ['[class*="plan"]', '[class*="task"]', '[class*="card"]', 'li']:
            try:
                elements = page.query_selector_all(sel)
            except Exception:  # noqa: BLE001
                continue
            for el in elements:
                try:
                    if not el.is_visible():
                        continue
                    text = (el.inner_text() or "").strip().replace("\n", " ")
                    if not text or len(text) > 120:
                        continue
                    if any(k in text for k in ("去学习", "继续学习", "未完成", "进行中", "开始学习")):
                        return el
                except Exception:  # noqa: BLE001
                    continue
        return None

    @staticmethod
    def _card_title(card):
        try:
            return (card.inner_text() or "").strip().replace("\n", " ")[:80]
        except Exception:  # noqa: BLE001
            return "任务点"

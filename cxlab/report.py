# -*- coding: utf-8 -*-
"""完成状态汇总：Markdown 报告 + JSON 明细。"""
import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from .persistence import atomic_text
from .logutil import mask_text

STATUS_LABEL = {
    "done": "已完成",
    "failed": "失败",
    "manual": "需人工",
    "skipped": "跳过",
}
STATUS_ICON = {
    "done": "[OK]",
    "failed": "[XX]",
    "manual": "[!!]",
    "skipped": "[--]",
}


class Report:
    def __init__(self, output_dir, course_name, log):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.course_name = course_name or "未指定课程"
        self.log = log
        self.rows = []
        self.outcome = "finished"
        self.exit_code = 0
        self.chapter_results = []
        self.start = datetime.now()
        self.current_course = ""
        # 进行中快照：进程被强制终止（休眠/关机/被杀，退出码 1073807364 那种）时
        # finally 不会执行，没有它就一点汇总统计都留不下。
        self.run_id = uuid4().hex
        self.progress_path = self.output_dir / f"完成报告_进行中_{self.run_id}.json"

    def set_course(self, name):
        """多课程模式下给分组加课程前缀。"""
        self.current_course = name or ""

    def _snapshot(self):
        """把当前进度落盘；失败不影响主流程。"""
        try:
            atomic_text(
                self.progress_path,
                json.dumps({
                    "run_id": self.run_id,
                    "course": self.course_name,
                    "start": self.start.strftime("%Y-%m-%d %H:%M:%S"),
                    "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "in_progress": True,
                    "counts": self.counts(),
                    "rows": self.rows,
                }, ensure_ascii=False),
            )
        except (OSError, TypeError, ValueError) as exc:
            self.log.warning("快照保存失败 [%s] %s", self.run_id, type(exc).__name__)

    def add(self, group, title, status, note=""):
        if self.current_course:
            group = f"{self.current_course} / {group}"
        self.rows.append({
            "group": group,
            "title": title,
            "status": status,
            "status_label": STATUS_LABEL.get(status, status),
            "note": mask_text(note) if isinstance(note, str) else note,
            "time": datetime.now().strftime("%H:%M:%S"),
        })
        self._snapshot()

    def counts(self):
        c = {"done": 0, "failed": 0, "manual": 0, "skipped": 0}
        for r in self.rows:
            c[r["status"]] = c.get(r["status"], 0) + 1
        return c

    def write(self):
        ts = self.start.strftime("%Y%m%d_%H%M%S")
        c = self.counts()
        total = sum(c.values())

        md = [
            f"# 学习通课程完成情况汇总 — {self.course_name}",
            "",
            f"- 开始时间：{self.start.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- 结束时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"- 运行结果：{self.outcome}（退出码 {self.exit_code}）",
            f"- 事件条目：{total}（已完成 {c['done']} / 失败 {c['failed']} / 需人工 {c['manual']} / 跳过 {c['skipped']}）",
            "",
            "## 分章节明细",
            "",
            "| 章节/分组 | 任务点 | 状态 | 说明 | 时间 |",
            "| --- | --- | --- | --- | --- |",
        ]
        # 按章节分组输出
        groups = {}
        for row in self.rows:
            groups.setdefault(row["group"], []).append(row)
        for group, rows in groups.items():
            g_cell = str(group).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
            for row in rows:
                t_cell = str(row["title"][:60]).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
                n_cell = str(row["note"][:60]).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
                md.append(
                    f"| {g_cell} | {t_cell} | {STATUS_ICON.get(row['status'], '')} "
                    f"{row['status_label']} | {n_cell} | {row['time']} |"
                )
        md += [
            "",
            "## 统计",
            "",
            f"- 已完成：{c['done']}",
            f"- 失败：{c['failed']}",
            f"- 需人工处理：{c['manual']}",
            f"- 跳过（已完成/无任务）：{c['skipped']}",
            "",
            "> 说明：「需人工」的条目已在浏览器中打开或给出提示，请手动完成后再运行一次程序复核。",
            "",
        ]
        md_path = self.output_dir / f"完成报告_{ts}_{self.run_id}.md"
        atomic_text(md_path, "\n".join(md))

        json_path = self.output_dir / f"完成报告_{ts}_{self.run_id}.json"
        atomic_text(
            json_path,
            json.dumps({
                "course": self.course_name,
                "start": self.start.strftime("%Y-%m-%d %H:%M:%S"),
                "end": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "run_id": self.run_id,
                "outcome": self.outcome,
                "exit_code": self.exit_code,
                "chapter_results": self.chapter_results,
                "counts": c,
                "rows": self.rows,
            }, ensure_ascii=False, indent=2),
        )
        self.log.info(f"完成报告: {md_path.resolve()}")
        self.log.info(f"汇总统计: 已完成 {c['done']} / 失败 {c['failed']} / 需人工 {c['manual']} / 跳过 {c['skipped']}")
        # 正常写完正式报告后，进行中快照就没有意义了（留着会让人误以为本轮没跑完）
        try:
            self.progress_path.unlink(missing_ok=True)
        except OSError as exc:
            self.log.warning("快照清理失败 [%s] %s", self.run_id, type(exc).__name__)
        return md_path, json_path

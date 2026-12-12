# -*- coding: utf-8 -*-
"""浏览器会话管理：启动 Edge/Chrome、登录态持久化、新标签页捕获、会话保活。"""
import json
import re
import time
from pathlib import Path

from .persistence import atomic_text

# 网络层错误标记（与"登录失效"区分开）
NET_ERROR_MARKERS = (
    "ERR_INTERNET_DISCONNECTED", "ERR_CONNECTION", "ERR_NAME_NOT_RESOLVED",
    "ERR_TIMED_OUT", "ERR_NETWORK_CHANGED", "ERR_PROXY", "ERR_ADDRESS_UNREACHABLE",
    "ERR_EMPTY_RESPONSE", "ERR_SOCKET", "ERR_FAILED", "ERR_ABORTED", "CONNECTION REFUSED",
    "TIMEOUT", "ECONNREFUSED", "ENOTFOUND", "SOCKET HANG UP", "CONNECTION CLOSED",
)

from playwright.sync_api import sync_playwright

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

KEEPALIVE_URL = "https://i.chaoxing.com/"
KEEPALIVE_INTERVAL_S = 240

# 平台多终端提示原文：「您的账号于22:00在一台谷歌内核浏览器设备登入章节页面。多终端登录可能会被判定异常学习。」
# 这条提示只是"有设备登录过"的通知，**并不等于本机会话已被顶下线**：
# 本程序自己用的就是 Edge/Chrome（谷歌内核），自身的重新登录/拉取课程也会触发它。
MT_NOTICE_RE = re.compile(r"于(\d{1,2}:\d{2})在一台(.+?)登入")


class BrowserSession:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self._last_keepalive = 0.0
        self.multi_terminal_alert = False
        self.multi_terminal_at = 0.0        # 最近一次多终端登录提示的时间
        self.multi_terminal_detail = ""     # 提示原文里的「时间/设备」摘要，便于判定是否自己触发
        self.multi_terminal_kicked = False  # 最近一次核验的结论：是否真的被顶号
        self.pw = self.browser = self.context = None
        try:
            self.pw = sync_playwright().start()
            self.browser = self._launch()
            storage = Path(cfg.state_dir) / "storage_state.json"
            ctx_kwargs = dict(
                user_agent=UA,
                viewport={"width": int(cfg.browser.window_width), "height": int(cfg.browser.window_height)},
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
            )
            if storage.exists():
                ctx_kwargs["storage_state"] = str(storage)
                log.info(f"已加载登录态文件: {storage}")
            self.context = self.browser.new_context(**ctx_kwargs)
            self.context.set_default_timeout(int(cfg.browser.page_timeout_ms))
            self.page = self.context.new_page()
            self.page.on("dialog", self._on_dialog)
            self._known_pages = {id(p) for p in self.context.pages}
            self.context.on("page", self._on_new_page)
            log.info(f"浏览器已启动 channel={self._channel_used} headless={cfg.browser.headless}")
        except BaseException:
            # 启动中断也要归还已经取得的资源，不能覆盖先前的登录态。
            self._close(save=False)
            raise

    # ---------------- 启动 ----------------
    def _launch(self):
        channel = self.cfg.browser.channel
        order = {
            "auto": ["msedge", "chrome", "chromium"],
            "msedge": ["msedge"],
            "chrome": ["chrome"],
            "chromium": ["chromium"],
        }.get(channel, ["msedge", "chrome", "chromium"])
        args = ["--disable-blink-features=AutomationControlled", "--start-maximized"]
        last_err = None
        for ch in order:
            try:
                self._channel_used = ch
                return self.pw.chromium.launch(
                    channel=ch,
                    headless=bool(self.cfg.browser.headless),
                    slow_mo=int(self.cfg.browser.slow_mo),
                    args=args,
                )
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                self.log.warning(f"以 {ch} 启动失败: {str(exc)[:120]}")
        # 最后尝试不带 channel（playwright 自带 chromium）
        try:
            self._channel_used = "chromium-bundled"
            return self.pw.chromium.launch(
                headless=bool(self.cfg.browser.headless),
                slow_mo=int(self.cfg.browser.slow_mo),
                args=args,
            )
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(
                "浏览器启动失败。请安装 Edge 或 Chrome，或先执行: python -m playwright install chromium\n"
                f"最后错误: {exc}\n首次错误: {last_err}"
            )

    # ---------------- 事件 ----------------
    def _on_dialog(self, dialog):
        """自动接受 alert/confirm/beforeunload 弹窗（学习通常见的离开确认）。"""
        try:
            msg = dialog.message or ""
            from .popups import unanswered_prompt
            if unanswered_prompt(msg):
                dialog.dismiss()
                self.log.warning("[页面对话框] 发现未完成题目的提示，已取消确认")
                return
            self.log.info(f"[页面对话框] {dialog.type}: {msg[:60]}")
            if any(k in msg for k in ("多终端登录", "谷歌内核浏览器设备登入")):
                self.multi_terminal_alert = True
                self.multi_terminal_at = time.time()
                m = MT_NOTICE_RE.search(msg)
                self.multi_terminal_detail = (f"{m.group(1)} 于 {m.group(2)}" if m else msg[:60])
                # 只是"有设备登录过"的通知，本机会话是否被顶号以 probe_session 探测为准，
                # 不在此处直接断定掉线（自身重新登录同样会弹出这条）。
                self.log.warning(f"[多终端提示] {self.multi_terminal_detail}；"
                                 "是否真被顶号以会话探测为准，将立即核验")
            dialog.accept()
        except Exception:  # noqa: BLE001
            pass

    def _on_new_page(self, page):
        self._known_pages.add(id(page))
        page.on("dialog", self._on_dialog)
        self.log.info(f"[新标签页] {page.url[:80]}")

    # ---------------- 登录态 ----------------
    @property
    def state_file(self):
        return Path(self.cfg.state_dir) / "storage_state.json"

    def state_exists(self):
        return self.state_file.exists()

    def save_state(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_text(self.state_file, json.dumps(self.context.storage_state(), ensure_ascii=False))
        self.log.info(f"登录态已保存: {self.state_file.resolve()}")

    # ---------------- 新标签页捕获 ----------------
    # ---------------- 会话健康探测 ----------------
    def probe_session(self, timeout_ms=15000, url=None):
        """探测当前会话状态 → 'ok' / 'logged_out' / 'offline' / 'unknown'。

        - offline   ：网络层错误（ERR_INTERNET_DISCONNECTED 等），与登录无关
        - logged_out：被重定向到登录页/401/页面要求先登录（如手机端登录把电脑端顶下线）
        """
        url = url or "https://mooc1.chaoxing.com/visit/interaction"
        try:
            resp = self.context.request.get(url, timeout=timeout_ms, max_redirects=5)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).upper()
            if any(k in msg for k in NET_ERROR_MARKERS):
                return "offline"
            return "unknown"
        try:
            final = (resp.url or "").lower()
            if "passport" in final or "/login" in final:
                return "logged_out"
            if resp.status in (401, 403):
                return "logged_out"
            body = (resp.text() or "")[:6000]
            if any(k in body for k in ("请先登录", "请登录后", "登录超时", "账号在别处登录", "您的账号已在其他设备")):
                return "logged_out"
            if not any(c.get("name") in ("_uid", "UF") for c in self.context.cookies()):
                return "logged_out"
            return "ok"
        except Exception:  # noqa: BLE001
            return "unknown"

    def click_capture(self, page, element, wait_s=10):
        """点击元素；若打开新标签页则返回新页面，否则返回原页面。

        若有 humanizer，则用拟人化点击（鼠标轨迹 + 随机延时）。
        """
        before_url = page.url
        before = {id(p) for p in self.context.pages}
        try:
            if getattr(self, "humanizer", None) is not None:
                self.humanizer.click(page, element, timeout=10000)
            else:
                element.click(timeout=10000)
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"点击失败: {str(exc)[:100]}")
            return page, False
        deadline = time.time() + wait_s
        while time.time() < deadline:
            for p in self.context.pages:
                if id(p) not in before:
                    try:
                        p.bring_to_front()
                    except Exception:  # noqa: BLE001
                        pass
                    self.log.info(f"任务页已在新标签打开: {p.url[:80]}")
                    return p, True
            if page.url != before_url:
                return page, False
            time.sleep(0.2)
        return page, False

    def close_page(self, page):
        """关闭非主页面。"""
        try:
            if page and not page.is_closed() and id(page) != id(self.page):
                page.close()
        except Exception:  # noqa: BLE001
            pass

    # ---------------- 保活 ----------------
    def keep_alive(self, force=False):
        """周期性轻请求，维持会话 cookie 活跃。"""
        now = time.time()
        if not force and now - self._last_keepalive < KEEPALIVE_INTERVAL_S:
            return
        self._last_keepalive = now
        try:
            self.context.request.get(KEEPALIVE_URL, timeout=30000)
        except Exception:  # noqa: BLE001
            pass

    # ---------------- 收尾 ----------------
    def close(self):
        self._close(save=True)

    def _close(self, *, save):
        if getattr(self, "_closed", False):
            return
        self._closed = True
        actions = []
        if save and self.context is not None:
            actions.append(("保存登录态", self.save_state))
        for name, resource, method in (("上下文", self.context, "close"),
                                       ("浏览器", self.browser, "close"),
                                       ("驱动", self.pw, "stop")):
            if resource is not None:
                actions.append((name, getattr(resource, method)))
        for label, action in actions:
            try:
                action()
            except (Exception, KeyboardInterrupt) as exc:
                if getattr(self, "log", None):
                    self.log.warning("会话收尾失败 [%s] %s", label, type(exc).__name__)

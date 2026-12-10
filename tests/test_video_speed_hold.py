# -*- coding: utf-8 -*-
"""倍速保持的端到端验证（真浏览器 + 真视频，需手动开启）。

背景：日志写着「采用 3x」，实测播放进度却按 1.00x 推进。原因是轮询循环只读
playbackRate 从不重设，播放器把它改回 1x 后程序全程无察觉。

做法：ffmpeg 生成一段 24 秒视频，页面在开始播放 2 秒后把 playbackRate 改回 1
（模拟平台的防刷课）。同一个页面跑两遍：
  A) 现有代码            → 应在下一次轮询发现并改回 3x，用时约 11 秒
  B) 对照组：屏蔽保持逻辑 → 倍速停在 1x，用时约 22 秒
B 必须明显更慢，否则说明这个页面根本复现不出问题，A 的通过也没有意义。

需要 ffmpeg 和本机 Edge/Chrome，且带时序断言，所以默认跳过，CI 不跑：
    CXLAB_LIVE=1 .venv\\Scripts\\python.exe tests/test_video_speed_hold.py
"""
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DURATION = 24          # 视频时长（秒）
RESET_AFTER = 2.0      # 播放开始多久后把倍速改回 1x

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {name} {extra}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>player</title></head>
<body style="margin:0">
<video id="v" src="../../clip.mp4" preload="auto" muted style="width:640px;height:480px"></video>
<div class="vjs-big-play-button" id="btn"
     style="position:absolute;left:40px;top:40px;width:80px;height:80px;
            background:#337ab7;border-radius:50%"></div>
<script>
  const v = document.getElementById('v');
  document.getElementById('btn').addEventListener('click', () => v.play());
  // 模拟平台防刷课：播放开始 2 秒后把倍速悄悄改回 1x（只做一次）
  v.addEventListener('playing', () => {
    setTimeout(() => { v.playbackRate = 1; }, __RESET_MS__);
  }, { once: true });
</script>
</body></html>
""".replace("__RESET_MS__", str(int(RESET_AFTER * 1000)))


class _Session:
    multi_terminal_alert = False

    def keep_alive(self):
        return None


class _Popup:
    def tick(self, page=None):
        return None


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.INFO)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def run_once(video_mod, cfg, page, url, neutralize_hold):
    """跑一遍 play_video，返回 (状态, 循环用时秒, 日志列表)。"""
    cap = _Capture()
    log = logging.getLogger(f"speed.{len(cap.messages)}{neutralize_hold}")
    log.setLevel(logging.INFO)
    log.handlers = [cap]
    orig_probe, orig_set_rate = video_mod.probe_playback_rate, video_mod.JS_SET_RATE

    if neutralize_hold:
        def probe_then_disarm(el, max_rate=3.0):
            got = orig_probe(el, max_rate)          # 探测照常：播放器接受 3x
            video_mod.JS_SET_RATE = "(el, rate) => el.playbackRate || 1"   # 之后的重设变成空操作
            return got
        video_mod.probe_playback_rate = probe_then_disarm

    try:
        page.goto(url, wait_until="load")
        status, _note = video_mod.play_video(_Session(), cfg, log, page, _Popup(), None)
    finally:
        video_mod.probe_playback_rate, video_mod.JS_SET_RATE = orig_probe, orig_set_rate
        log.handlers = []

    elapsed = None
    for msg in cap.messages:
        m = re.search(r"播放完成（用时 ([\d.]+) 分钟）", msg)
        if m:
            elapsed = float(m.group(1)) * 60
    return status, elapsed, cap.messages


def main():
    if os.environ.get("CXLAB_LIVE") != "1":
        print("[SKIP] 默认不跑（需 ffmpeg + 本机浏览器，且带时序断言）。"
              "开启：设置环境变量 CXLAB_LIVE=1")
        return 0
    if not shutil.which("ffmpeg"):
        print("[SKIP] 未找到 ffmpeg，无法生成测试视频")
        return 0

    from playwright.sync_api import sync_playwright
    from cxlab import video as video_mod
    from cxlab.config import DEFAULTS, Config
    import copy
    cfg = Config(copy.deepcopy(DEFAULTS))

    work = Path(tempfile.mkdtemp())
    clip = work / "clip.mp4"
    r = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
         "-t", str(DURATION), "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
         str(clip)],
        capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0 or not clip.exists():
        print(f"[SKIP] ffmpeg 生成测试视频失败：{(r.stderr or '')[:120]}")
        return 0
    player_dir = work / "modules" / "video"
    player_dir.mkdir(parents=True)
    (player_dir / "index.html").write_text(PAGE, encoding="utf-8")
    url = (player_dir / "index.html").resolve().as_uri()

    with sync_playwright() as p:
        browser = None
        for ch in ("msedge", "chrome"):
            try:
                browser = p.chromium.launch(channel=ch, headless=True,
                                            args=["--autoplay-policy=no-user-gesture-required"])
                break
            except Exception:  # noqa: BLE001
                continue
        if browser is None:
            print("[SKIP] 本机没有可用的 Edge/Chrome")
            return 0
        ctx = browser.new_context()

        page_a = ctx.new_page()
        st_a, sec_a, logs_a = run_once(video_mod, cfg, page_a, url, neutralize_hold=False)
        page_a.close()
        page_b = ctx.new_page()
        st_b, sec_b, logs_b = run_once(video_mod, cfg, page_b, url, neutralize_hold=True)
        page_b.close()
        browser.close()

    print()
    check("A 正常播完", st_a == "done", f"(status={st_a})")
    check("B 正常播完", st_b == "done", f"(status={st_b})")
    if sec_a is None or sec_b is None:
        check("两边都记录到播放用时", False, f"(A={sec_a}, B={sec_b})")
        print(f"\n通过 {PASS} / 失败 {FAIL}")
        return 1
    warned = any("播放器把倍速改回" in m for m in logs_a)
    check("A 发现倍速被改回并重设", warned)
    rate_line = next((m for m in logs_a if "实际倍速" in m), "")
    check("A 进度日志带「实际倍速」字段", bool(rate_line), f"({rate_line.strip()[:60]})")
    check(f"A 用时明显短于视频时长（{sec_a:.0f}s < {DURATION * 0.6:.0f}s）", sec_a < DURATION * 0.6)
    check(f"B 对照组确实退回了 1x（{sec_b:.0f}s ≥ {DURATION * 0.75:.0f}s）", sec_b >= DURATION * 0.75,
          "—— 若这条不过，说明页面没复现出问题")
    check(f"A 比 B 快（{sec_a:.0f}s vs {sec_b:.0f}s，至少快 5s）", sec_b - sec_a >= 5)

    print(f"\n通过 {PASS} / 失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

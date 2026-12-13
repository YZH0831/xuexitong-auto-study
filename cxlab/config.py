# -*- coding: utf-8 -*-
"""配置加载：YAML -> 带默认值的配置对象。"""
import copy
import sys
from pathlib import Path

import yaml

DEFAULTS = {
    "account": {
        "phone": "",
        "password": "",
        "login_method": "qr",
        "sms_code": "",
    },
    "course": {
        "name_contains": "*",
        "url": "",
        "skip_completed": True,
        "skip_no_task_nodes": True,   # 无任务点的知识点（纯图文/未布置任务）直接跳过
        "scope": "chapters",
        "selected_courses": [],     # 精确指定要跑的课程（名称关键词或 courseId），非空时优先
        "exclude_courses": [],      # 排除的课程（名称关键词或 courseId）
        "pick_interactively": False,  # 运行时在控制台勾选课程（字母多选）
        # ---- 截止日期 / 课程状态判定 ----
        "deadline_policy": "skip",       # skip=自动排除已结束/已退课/已过期 | mark=仅标记不排除 | all=不判断
        "skip_ended_courses": True,      # 读取平台「已结束课程/已退课课程」列表（权威依据）
        "skip_past_deadline": True,      # 卡片结束时间已过 → 排除
        "skip_not_started": False,       # 未开课（开课时间在未来）→ 排除
        "unknown_status_policy": "keep",  # 无日期信息时：keep=照常处理 | skip=排除
        "deadline_overrides": {},        # 手工覆盖：{"课程名": "2026-10-31"}；填"忽略"=强制处理
        "lesson_selection": {
            "mode": "all",          # all=全部课时 | index=按序号筛选 | pick=运行时交互选择
            "indexes": "",          # mode=index 时生效，如 "1-5,8"（也支持字母 A,C）
            "per_course": {},       # 按课程分别指定课时，如 {"实验室安全": "1-3"}
        },
    },
    "browser": {
        "channel": "auto",
        "headless": False,
        "slow_mo": 50,
        "window_width": 1600,
        "window_height": 900,
        "page_timeout_ms": 45000,      # 页面操作默认超时（网络慢可调到 60000）
        "nav_retry": 3,                # 页面打开失败重试次数
    },
    "login": {
        "qr_timeout_s": 300,
        "max_retry": 3,
        "nav_timeout_ms": 60000,       # 打开登录页的超时时间
        # ---- 掉线自愈（单端登录：手机端登录会把电脑端顶下线）----
        "auto_relogin": True,            # 检测到掉线后自动重新登录
        "check_interval_s": 60,          # 会话健康探测间隔（秒）
        "relogin_max_attempts": 3,       # 每次掉线的密码重登录尝试次数
        "max_relogin_per_hour": 6,       # 每小时最多自动重登录次数
        "relogin_cooldown_s": 600,       # 触发上限后的冷却时长（秒）
        # ---- 多终端登录提示：等待后自动重连，不再永久暂停本轮 ----
        "multi_terminal_reconnect_wait_s": 60,   # 提示后等待多少秒再重连
        "multi_terminal_max_retry": 5,           # 本轮最多自动重连几次，超过才暂停本轮
        "net_retry_delays_s": [15, 30, 60, 120, 300],   # 断网重试退避序列（秒）
        "qr_wait_s": 300,                # 需人工扫码时的等待时长（秒）
    },
    "video": {
        # 每个视频开始前探测播放器倍速能力；平台明确写“禁止倍速”时才锁 1x。
        # 完成后按页面完成线（常见 90%）停止，不再一律播到 100%。
        "speed": 3.0,
        "duration_required_1x": True,
        "answer_popup_quiz": True,   # 视频弹题：本地题库 → 联网搜题 → 大模型，均失败才转人工
        # 弹题的联网方式。弹题出现时视频是暂停的，搜得越久卡得越久，而且搜索额度是整轮共享的：
        #   single = 单源搜一次（默认：约 8 秒、耗 1 次额度）
        #   cross  = 双源核对（最准，但一道题最多 4 次额度、约 35 秒）
        #   off    = 不联网，直接走大模型
        "popup_online_mode": "single",
        "timeout_per_video_min": 120,
        "poll_interval_s": 3,
    },
    "document": {
        "page_delay_ms": 1500,
        "dwell_last_page_s": 10,
        "read_duration_1x": True,
        "max_seconds": 900,
    },
    "quiz": {
        # ---- 大模型答题（OpenAI 兼容接口；不填 Key 则自动跳过）----
        "llm": {
            "enabled": False,
            "base_url": "https://api.deepseek.com/v1",
            "api_key": "",
            "model": "deepseek-flash",
            "reasoning_effort": "",
            "min_confidence": 0.62,
            "verify_below": 0.0,        # 自报置信度低于此值→触发联网复核；0=关闭（按题型自行开启）
            # 二次复核：程序自主判断触发（置信低/解析可疑），再唤起一次 DeepSeek 独立作答，
            # 两次一致才提置信采纳、冲突则降置信交联网仲裁。高置信题不复核，省 API。
            "recheck_enabled": True,
            "recheck_below": 0.80,      # 自报置信低于此值→触发二次复核
            "max_rechecks": 40,         # 单次运行最多复核次数（防刷爆额度）
            "timeout_s": 30,
            "max_calls": 200,
            "temperature": 0,
            "cross_check_with_search": False,
        },
        "on_unknown": "skip",
        "max_attempts": 1,
        "answers_file": "data/answers.json",
        "pool_file": "data/question_pool.json",
        "decode_font": True,          # 用加密字体映射还原题面（学习通 cxSecretStyle）
        "font_table": "data/font_map_table.json",   # 标准字形哈希表
        # ---- 第三方题库接口（比网页搜索准得多，命中率 90%+；命中即止）----
        "tiku": {
            "enabled": False,          # 填好 provider/token 后改 true
            "auto_start": True,        # 本地 tikuAdapter 未启动时自动拉起
            "timeout_s": 12,
            "max_calls": 300,          # 单次运行最多查询次数
            "min_stem_len": 6,         # 题干太短不查（容易误命中）
            "providers": [
                # {"type": "icodef", "token": "你的token"},
                # {"type": "enncy", "token": "你的token"},
                # {"type": "tikuadapter", "url": "http://127.0.0.1:8060"},
            ],
        },
        "online_search": {
            "cross_check": True,
            "conflict_policy": "prefer_zuoyebang",
            "enabled": True,          # 本地题库未命中时联网搜题
            "engine": "bing",         # bing | baidu
            "max_searches": 40,       # 单次运行最多联网搜索次数（频率控制）
            "min_interval_s": 8,      # 两次搜索的最小间隔（防触发风控）
            "timeout_s": 20,
            "skip_when_obfuscated": True,  # 题面被字体混淆时跳过联网搜索（搜了也没用）
            # ---- 后台搜题 ----
            # true=先用 HTTP 直取搜索页（不开窗口、不抢焦点，视频页不会转入后台被平台停表）；
            # 取不到有效内容才退回独立小窗。false=一律开小窗。
            "background_fetch": True,
            "search_window_width": 460,    # 退路小窗尺寸（像素）
            "search_window_height": 360,
            # 双源核对一道题最多耗 4 次搜索（两源 × 主查询+兜底）。剩余额度低于此值时
            # 本题退化为单源，把额度留给后面的题，避免前几章就把 40 次吃光。
            "quota_reserve": 8,
        },
    },
    "humanize": {
        "enabled": True,              # 拟人化操作（鼠标轨迹/随机延时/滚动）
        "click_before_ms": [200, 900],   # 点击前随机延时
        "click_after_ms": [300, 1200],   # 点击后随机延时
        "mouse_steps": [8, 20],          # 鼠标移动轨迹分段数
        "scroll_times": [1, 3],          # 任务前随机滚动次数
        "scroll_step_px": [200, 600],
        "long_pause_every": 6,           # 每 N 个任务插入一次长暂停（0=关闭）
        "long_pause_s": [15, 45],
    },
    "safety": {
        "max_runtime_min": 0,        # 单次运行最长时长(分钟)，0=不限
        "max_tasks_per_run": 0,      # 单次最多处理任务点数，0=不限
        "min_task_interval_s": 3,    # 任务之间的最小间隔(秒)
        "stop_on_risk": False,       # 遇风控页是否直接停止（False=暂停等人工）
        "retry_rounds": 2,           # 未完成的知识点在本轮末尾重试几轮（不会直接跳过）
        "confirm_before_run": False,  # 是否在执行前要求确认（交互选择模式下自动为 True）
        # 默认关闭：无界面 WorkBuddy/TRAE CLI 拿不到正在运行的浏览器会话，
        # 实测多次唤起均无法修好（还常因 CLI 未登录直接退出），只会白等+堆请求文件。
        # 需要时把 enabled 改 true，或用 command 接自己的修复脚本。
        "local_repair": {
            "enabled": False,
            "timeout_s": 30,
            "workbuddy_exe": "",
            "trae_exe": "",
            # 可选命令模板，占位符 {request} / {response} / {prompt} 会被替换为实际路径。
            # 例：["python", "tools/local_repair_agent.py", "--request", "{request}", "--response", "{response}"]
            "command": [],
        },
    },
    "homework": {
        "mode": "manual",
        "answer_text": "本人已完成本课程全部内容的学习，现将作业提交。",
    },
    "popup": {
        "auto_close": True,
        "pause_on_antispider": True,
        "check_interval_s": 5,       # 弹窗探测间隔(秒)：越大越省性能，弹窗仍会被捕获
    },
    "output_dir": "output",
    "state_dir": "state",
    "log_dir": "logs",
    "log_level": "INFO",
}


class Config(dict):
    """支持属性访问的字典：cfg.account.phone。"""

    def __getattr__(self, item):
        try:
            value = self[item]
        except KeyError as exc:
            raise AttributeError(item) from exc
        if isinstance(value, dict) and not isinstance(value, Config):
            value = Config(value)
            self[item] = value
        return value

    def __setattr__(self, key, value):
        self[key] = value


class ConfigError(ValueError):
    """配置语法或结构无法用于运行。"""


_OPTIONAL_SECTIONS = {
    "course.deadline_overrides", "course.lesson_selection.per_course",
    "quiz.llm", "quiz.tiku", "safety.local_repair",
}


def _deep_merge(base: dict, override: dict, prefix: str = "") -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(result.get(key), dict):
            section = f"{prefix}{key}"
            if isinstance(value, dict):
                value = _deep_merge(result[key], value, f"{section}.")
            elif value or section not in _OPTIONAL_SECTIONS:
                raise ConfigError(f"{section} 必须是 YAML 字典")
        result[key] = value
    return result


def _resolve_relative(cfg: Config, base: Path) -> None:
    """把相对目录/文件路径解析到配置文件所在目录，保证在任意工作目录下运行都一致。"""
    for key in ("output_dir", "state_dir", "log_dir"):
        p = Path(str(cfg[key]))
        if not p.is_absolute():
            cfg[key] = str((base / p).resolve())
    for key in ("answers_file", "pool_file", "font_table"):
        p = Path(str(cfg["quiz"][key]))
        if not p.is_absolute():
            cfg["quiz"][key] = str((base / p).resolve())


def parse_config(text: str, *, allow_empty: bool = True) -> Config:
    try:
        user_cfg = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f"（第 {mark.line + 1} 行，第 {mark.column + 1} 列）" if mark else ""
        raise ConfigError(f"YAML 语法有误{location}") from exc
    except RecursionError as exc:
        raise ConfigError("YAML 配置嵌套层级过多") from exc
    except (ValueError, OverflowError) as exc:
        raise ConfigError("YAML 配置包含无效的数值或日期") from exc
    if user_cfg is None and allow_empty:
        user_cfg = {}
    if not isinstance(user_cfg, dict):
        raise ConfigError("配置顶层必须是 YAML 字典")
    cfg = Config(_deep_merge(DEFAULTS, user_cfg))

    # 基础校验
    method = cfg.account.login_method
    if method == "password" and (not cfg.account.phone or not cfg.account.password):
        raise ConfigError("login_method=password 时必须填写 account.phone 和 account.password")
    if not cfg.course.name_contains and not cfg.course.url:
        raise ConfigError("请至少填写 course.name_contains（课程名关键词）或 course.url")
    if method not in ("qr", "password"):
        raise ConfigError("account.login_method 必须是 qr 或 password")
    if cfg.course.scope not in ("chapters", "task_center", "both"):
        raise ConfigError("course.scope 必须是 chapters、task_center 或 both")
    # 兼容历史配置中的数字字符串，拒绝隐式 bool("false") 和 int(True)。
    browser = cfg.browser
    flag = browser.headless
    if isinstance(flag, str) and flag.strip().lower() in ("true", "false"):
        browser.headless = flag.strip().lower() == "true"
    elif type(flag) is int and flag in (0, 1):
        browser.headless = bool(flag)
    elif type(flag) is not bool:
        raise ConfigError("browser.headless 必须是布尔值")
    for field, minimum in (("window_width", 1), ("window_height", 1),
                           ("slow_mo", 0), ("page_timeout_ms", 0)):
        value = browser[field]
        if isinstance(value, str) and value.strip().isdecimal() and len(value.strip()) <= 10:
            value = int(value)
        if type(value) is not int or not minimum <= value <= 2147483647:
            raise ConfigError(f"browser.{field} 必须是 {minimum} 至 2147483647 的整数")
        browser[field] = value
    if cfg.homework.mode not in ("manual", "auto"):
        raise ConfigError("homework.mode 必须是 manual 或 auto")
    if cfg.quiz.on_unknown not in ("pause", "skip", "submit_blank"):
        raise ConfigError("quiz.on_unknown 应为 skip，兼容旧配置值 pause 和 submit_blank")
    cfg.quiz.on_unknown = "skip"
    return cfg


def load_config(path: str | Path) -> Config:
    cfg_path = Path(path)
    try:
        cfg = parse_config(cfg_path.read_text(encoding="utf-8"))
        _resolve_relative(cfg, cfg_path.resolve().parent)
        return cfg
    except FileNotFoundError:
        sys.exit(f"[配置错误] 配置文件不存在: {cfg_path.resolve()}")
    except UnicodeError:
        sys.exit("[配置错误] 配置文件必须使用 UTF-8 编码")
    except (OSError, ValueError) as exc:
        sys.exit(f"[配置错误] {exc}")

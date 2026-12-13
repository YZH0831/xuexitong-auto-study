# 学习通自动化助手维护约定

## 先确认工作对象

- 在改动前核对 Git 根目录、分支、提交、工作区和 VERSION。Windows 桌面快捷方式通常使用工程内的 pythonw.exe 启动 tools/web_ui.py --desktop。核对目标、参数、工作目录和正在运行的实例。开发副本与在用安装可能不同。
- 用干净的独立分支或副本。保留用户改动。按职责小步提交，记录基线及恢复点。未经授权不覆盖桌面安装、不迁移用户数据、不推送、不合并、不打标签、不发布、不删除已有发布或制品。
- 删除或缩减功能、改变公开接口或默认行为、调整信任边界、降低质量检查要求、新增运行依赖、跨仓库修改和实机操作需单独确认。遵守平台权限及学术诚信要求，不扩展越权、规避限制或代答能力。

## 入口和行为

- setup.bat、start.bat、webui.bat、run.bat、run_dry.bat 及快捷方式连接本地控制台与 main.py。tools/web_ui.py 只绑定回环地址，保留 Host、请求来源、互斥与进程所有权检查。启动登记持有 START_LOCK，读取受管状态使用 _job_snapshot，外部任务看 cxlab/run_activity.py 的活动锁，不凭日志时间结束其他进程。
- main.py 读取 cxlab/config.py 并登记运行。cxlab/runner.py 负责调度与独立收尾，browser.py 只清理本次取得的资源。保留共享服务的额度和节流限制。试运行允许登录、扫描与本地导出，不能分派实际处理器。保护停止向上传递，退出码 2。用户中断为 130。成功退出不等于所有章节完成。
- _review_chapter 解释证据，_finish_chapter 写状态。未确认保留 manual 事件和 unknown 汇总，本轮不重复。课程和章节 ID 区分同名记录，重试不得跨课。报告 rows 是事件，chapter_results 是最终判定。保留旧配置迁移、题库两种映射、损坏原件、同目录原子替换、协作锁、独立运行标识及 DPAPI。
- 仅用临时数据。不得读取、提交、打印或分发真实 config.yaml 及备份、state、logs、output、私人题库、浏览器资料、Cookie、令牌和密文。不要在有私人文件的安装中运行全目录扫描、构建或测试。不要把真实值写进断言、诊断或证据包。

## 开发和验收

使用独立 Python 3.10+ 环境、Git 和 Node.js。安装开发依赖后离线验证，无需浏览器或账号。

~~~text
python -m pip install -r requirements-quality.txt
pytest -q
python -m pytest -q --check-inventory
python tools/check_secrets.py --staged
python -B maintenance/quality.py --out ../quality-review
~~~

- 最后一条命令使用未占用的外部输出目录。检查索引、源码、Ruff、mypy、实际测试、历史节点、分支、轮询、ZIP 和入口。发布预检加 --release，不会推送。详见 docs/OFFLINE_TESTS.md 及 docs/PUBLISH.md。
- 测试从 pytest 入口运行。保留 tests/offline.py、conftest.py 的隔离和脚本子进程限制。仅指定测试允许本机回环。禁止真实外网、模型、浏览器及私人文件。十个实机或辅助脚本在 tests/inventory.py 中显式分开。
- 修复先复现失败，核定正确行为并写独立断言。新增功能先列默认值、兼容性和失败边界。重构先同输入对照返回值、状态、异常、清理、日志及落盘。通过受控故障证明测试有效，复核实际差异和副作用。不能证明兼容就撤回本次改动，勿覆盖他人文件。
- 新增或更名节点时对照 pytest --collect-only -q 审查 tests/collection.txt。同步检查 maintenance/history.txt 和分发清单。不能靠删除断言、修改预期、扩大跳过、屏蔽规则或自动重写清单让失败消失。
- 优先复核长流程 _process_chapter、_run_rounds、初始化前的可空资源、控制台并发边界、旧脚本隔离和低覆盖模块。比较同机同输入测量，避免用行数、覆盖比例或一次耗时代替真实验收。报告区分本地、远程及未执行项。

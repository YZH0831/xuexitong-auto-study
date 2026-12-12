# 离线回归与发布检查

使用干净的 Git 源码副本和独立 Python 3.10+ 环境。需要 Git 和 Node.js（CI 使用 24）。只在准备环境时安装依赖，无需下载浏览器。请勿在含私人配置或题库的目录运行分发和扫描工具。

```text
python -m pip install -r requirements-dev.txt
pytest -q
pytest -q --check-inventory
```

CI 关闭第三方插件自动加载（`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`）。不要用 Python 优化模式。测试目录由 pytest.ini 指定，执行单个源文件可能绕过隔离。开发配置仅随源码提供，产品分发包的文件白名单保持原样。

## 读懂结果

- tests/collection.txt 是受保护的最低收集清单。新增项照常运行。用 `pytest --collect-only -q` 核对变更，有意更名或更换测试时同步审查清单。CI 用 `--check-inventory` 拦截漏收、重复、无问题标记的 xfail 和非预期跳过。仅非 Windows 可跳过 12 项特定平台测试。在 Windows 上缺少 Node 也会让该检查失败。
- tests/inventory.py 列出 25 个过渡脚本，每个脚本在独立解释器中运行，计作一个 pytest 项。非零退出、空输出和带 [FAIL] 或 [SKIP] 的输出都会失败。子断言数不能由汇总反推。旧脚本里的 Win32 互斥检查仅在 Windows 运行，另有独立的跨进程互斥测试。
- F13 已修正。会话分类使用固定请求替身，B1–B5 继续运行。七处 Report 构造改回正确参数顺序，另读回实际快照和行数据。原实机探测单独保留，断言失败会向外传播。
- 阶段 2 保留了阶段 1 全部 156 个节点，并撤销 33 个旧缺陷的 xfail。清单已扩充到 197 项。回归测试均按正常通过或失败统计。以后新增已知缺陷时，使用 tests/defects.py 关联编号，普通断言、非预期异常和严格 XPASS 均不得被标为已知失败。
- 发布前对标签对应的同一提交执行 `python -m pytest -q --check-inventory --runxfail --tb=short`。当前保守策略要求 Windows、Ubuntu 上的所有适用契约均通过。旧标签如缺少开发配置也会阻断。普通测试任务中列出的 XFAIL 不能当成发布许可。本地打包工具本身不会执行这道检查。

## 已转为常规回归的历史问题与正确预期

表中模块均位于 tests/。按编号可在对应文件中查到断言和故障输入。

| 编号 | 模块 | 正确预期 |
|---|---|---|
| F01 | test_runner_contracts | 三类试运行均不分派有副作用的处理器，拒绝或安全处理错误模式 |
| F02 | test_distribution | 合成私人答案文件不得进入 ZIP |
| F03 | test_runner_contracts | 保护性停止应在解析前传到调用者 |
| F04 | test_runner_contracts | 未得到确认时不得报告已完成或登记 |
| F05 | test_runner_contracts | 前一课程的重试队列不得进入后一课程 |
| F06 | test_persistence | 保留旧映射，保护异常输入，避免交错保存丢项 |
| F07 | test_runner_contracts | 初始化、保存和关闭报错时仍释放已取得的资源 |
| F08 | test_persistence | 快照失败可见，同时运行的报告和快照互不覆盖 |
| F09 | test_persistence、test_distribution | 备份与异常输出不留敏感内容，忽略网页备份 |
| F10 | test_distribution | 检查暂存的实际字节并支持中文路径 |
| F11 | test_distribution | 缺少控制台页面、脚本或 BAT 时拒绝构建 |
| F12 | test_run_activity | 进程失败退出时不通知任务完成 |
| F14 | test_runner_contracts | 启动前检查尺寸与布尔值 |
| F15 | test_run_activity | 清理无人持锁的残缺登记 |

## 隔离边界

默认入口在收集前清理继承的凭据、代理和配置环境，重定向主目录和临时目录。每项使用独立工作目录。Python 审计钩子和替身限制网络、浏览器、敏感路径和子进程。测试执行期间还检查常用写操作的目标。即使业务层吞掉异常，违规记录仍会使运行失败。tests/test_isolation.py 验证这些限制。CLI 无效配置和旧脚本子进程也安装保护。

控制台测试允许 IPv4 回环，在临时端口运行测试服务器。按测试模块放行必要的 Python、Git、Node、命令解释器，Windows 用合成值调用 DPAPI。机制用于发现意外访问，不能隔离恶意代码、所有原生调用、第三方插件或所有获准子进程。使用无私人文件的临时工作副本。

以下 10 个脚本未在默认套件执行，也不计为测试通过或 pytest 跳过。tests/ 下的 test_quiz_submission_guard.py、test_video_speed_hold.py、test_videoquiz_mock.py、live_study_browser.py 需要浏览器或媒体环境。live_session_probe.py、live_search_channels.py、live_workbuddy_version.py 涉及本机状态、网络或已安装助手。bench.py、capture_font_fixture.py、smoke_test.py 为独立辅助脚本。实机验证需另行安排。

## 分支覆盖

在干净的临时副本根目录执行。先把环境变量 `CXLAB_TEST_COVERAGE` 设为 `1`，以收集旧脚本和临时分发脚本。用单独的工作区保存每轮统计，避免合并历史数据。

```text
python -m coverage run -m pytest -q --check-inventory --junitxml=offline.xml
python -m coverage combine
python -m coverage report
python -m coverage json
python tests/branch_report.py
```

统计 cxlab/、tools/。临时构建副本按源路径合并，未跟踪所有后代进程。主入口 main.py、测试代码和外部工具不在分母中。报告同时包含已知失败在断言前执行的路径。最后一条命令给出单独的分支命中比例，coverage report 的百分数混合了语句和分支。


## 阶段 2 的结果与数据契约

- 已确认完成的章节进入 done，确认未通过的进入 failed。处理器返回完成、平台复核未知时，事件以 manual 保持兼容，最终 chapter_results 写 unknown，本轮不重复分派。跳过仍为 skipped。作业只有点击证据时提示人工核对。
- 报告的 rows 与 counts 记录历次事件，chapter_results 记录章节复核和门控的最后结果，按课程序号及章节 ID 区分同名标题。取消为 cancelled，保护停止为 safety_stop，用户中断为 interrupted。退出码 0 仅说明进程正常退出。review 提示本轮存在失败或需核对事件，包括后来重试成功的历史事件。
- 进行中快照与正式报告名带独立运行标识。读者可按 完成报告_进行中_*.json、完成报告_*.md 匹配。只清理本次运行的快照。持久化使用同目录临时文件与原子替换，多个文件之间没有事务保证。并发写入题库、配置时使用稳定的同名 .lock 文件，文件存在不表示锁已被占用，运行中不要删除它。保障范围是遵守同一锁协议的本地写入进程。
- 配置备份会清空已识别的明文凭据，保留已加密的 API 密钥。恢复时需要重新填写已清空的字段。系统 Python 未安装 PyYAML 时，GUI 只处理可安全辨认的简单凭据行。复杂语法无法安全处理时停止保存。请勿在注释中放置秘密。
- 构建默认使用 Git 索引确定目录内的文件集合。已分发的 ZIP 通过 DISTRIBUTION-FILES.txt 记录可重打包路径。既无 Git 又无清单时仅使用显式列出的文件。分发清单不是签名，构建仍需使用可信源码。

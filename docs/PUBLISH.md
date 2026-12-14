# 发布检查与授权

## 源码预检

使用无私人数据的独立 Git 副本。获取推送、合并、打标签或正式发布授权之前只做本地检查。确认当前分支和目标提交，检查 git status -sb、git diff --check、git diff --cached 及远端指向。输出不得包含凭据。

~~~text
python -m pip install -r requirements-quality.txt
python tools/check_secrets.py --staged
python -B maintenance/quality.py --out ../quality-release --release
~~~

输出目录应在工程外且尚不存在。详见 [离线检查](OFFLINE_TESTS.md)。新增发布说明或包文件时人工核对 maintenance/distribution.txt。不要用本地成功替代远端检查。预提交钩子只有显式安装后才生效。索引扫描与工作区扫描均不覆盖整个 Git 历史。

## 推送与凭据

publish.bat 调用 tools/publish.py，使用当前分支。tools/publish.sh 沿用 main。两者会设置或更新 origin 并推送，使用前确认授权和目标。脚本的扫描只覆盖文件与索引，不能替代完整预检。不要把令牌放在 URL、命令行或脚本中。可以使用 SSH。HTTPS 使用无凭据地址和交互输入或受控环境变量。Git 需要支持 --config-env，认证头仅交给推送子进程。避免记录环境变量和网络跟踪日志。

旧脚本可能在本地 Git 远端地址中留下令牌。新脚本不自动迁移历史配置。如怀疑发生过泄露，先撤销或轮换凭据，再经授权清理既有配置及记录。不要展示旧地址原文。

## 正式发布

- 先核对 VERSION、cxlab/version.py、变更记录和目标标签 v加版本号。校验实际候选包可用下列命令，把示例中的版本替换为目标版本。
- 仅在明确授权后推送指定标签或手动触发工作流。先解析目标提交，两平台对同一提交完成预检，发布作业核对标签、提交与实际 ZIP。确认 Release 输出和附件，记录提交、工作流及恢复点。
- 重建同名发布可能先删除原发布。清理制品的工作流也具有删除权限。执行这类操作需单独授权。失败时保留证据，先恢复到验证过的提交再决定是否重发。

~~~text
python -B maintenance/quality.py --archive dist/chaoxing-auto-study-v1.3.6.zip --tag v1.3.6
~~~

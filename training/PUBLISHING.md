# GitHub 发布准备

目标 GitHub 仓库为 `https://github.com/pengwei3086-oss/skill`，仓库所有者已授权上传源码、测试、skill 与规划文档。当前发布是可复现的开发基线，发布不代表未修缺陷已经通过验收。

建议发布清单：

- `training/*.py`、`training/requirements.txt`、`training/README.md`、`training/data_interface.md`。
- `training/WORKFLOW.md`、`training/PUBLISHING.md`、本轮 Markdown 验收报告。
- `training/tests/*.py` 及本地 `training/tests/fixtures/`。
- `skills/file-share-training/` 全部维护文件。
- `todo_training.md`，提供验收需求背景。

不上传 `training/output/`、SQLite 历史库、测试运行日志/截图、完整分享链接、用户输入 xlsx/docx、虚拟环境、缓存、API key 或 Cookie。异机运行由用户另行提供输入清单；`local-demo` 不依赖私有 xlsx，安装依赖后可以独立演示核心链路。

后续发布前先核对现有仓库结构、分支和认证状态，再检查明确的待提交文件与差异；不要对原始资料目录直接 `git add .`。已有同名文件时先比较，不覆盖远程工作。仓库的 LICENSE 与数据公开权限沿用用户已有决定，不自行假设开源许可证。

初次离线 ZIP 保留在原工作区验收输出目录；GitHub 不上传 ZIP 或运行数据。仓库首页为跨机启动入口，后续实施任务见 `docs/AGENT_PLAN.md`，历史工作报告中的本地证据路径仅作追溯说明。

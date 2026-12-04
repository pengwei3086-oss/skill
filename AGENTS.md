# Agent 接手约定

本项目用于临时文件分享服务的流程训练、文件校验、次序表回放和验收。先读根 README、`docs/AGENT_PLAN.md`、`training/验收报告_2026-12-04.md`；接口变更先核对 `training/data_interface.md`。

## 当前范围

- 当前重点是修复已记录的 F01–F13，维护可调用 skill 和工作流；站点数量不作为要求。
- 一次接手一个计划任务，先确认依赖和文件归属，再实现、验证及交接。没有用户要求时不开展 Step9+、重新采集网址或公网批量上传。
- 用户指定了工作范围和公网测试目标时可按其授权执行；本地验收默认不联网，仅使用本地 HTTP fixtures。
- 当前独立契约测试有真实失败；不要删除断言、使用 expectedFailure 掩盖问题，或把“退出 0”当作唯一验收证据。修复前保留基线，修复后说明哪些用例转绿。

## 实现与数据

- `models.py`、`store.py`、`train.py` 是共享接口；修改时更新契约及调用方，不另建不兼容格式。
- `generated`、`verified`、`stale` 语义必须保留。只有真实下载且本次文件字节/SHA-256 通过，才能满足验证条件；回放不偷偷重训、不复用训练时链接冒充成功。
- 历史库先备份或 SQLite snapshot，避免覆盖；模型 key/Cookie/token 不入代码、日志或 git。测试用虚构凭据与 `.test` 域名。
- 不提交 `training/output/`、数据库、用户 xlsx/docx、浏览器下载文件、虚拟环境和原始运行证据。
- 根目录 README 和新增指南是对外启动入口。历史文档中的 `<PROJECT_ROOT>`、`<PYTHON_EXECUTABLE>` 需按本机填写，旧绝对路径不是依赖。

## 验证与交接

完整验收：`python -m training.workflow --mode acceptance`；本地演示：`python -m training.workflow --mode local-demo`。原有 `check_*.py` 脚本不是普通 pytest 自动发现套件，必须通过 workflow 或明确模块执行。

任务结束交接修改文件、复现命令、结果与证据位置、未测试部分及剩余缺陷。失败时如实报告；单项通过不得宣称全项目通过。提交和推送按用户授权，发布包只包含明确审查的文件。

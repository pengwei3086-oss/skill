# 文件分享训练 Skill 与工作流

这个仓库封装临时文件分享网站的流程探索、上传下载训练、SHA-256 文件校验、操作次序表回放和验收汇总，供其他 agent 接手维护和调用。这里的“训练”是形成可复用的网站操作序列，不是模型微调。

**当前状态：核心链路可运行，独立契约 12/12、原有自测 89/89、工作流 6/6 通过。** 2026-12-04 的基线结果为原有自测 89/89、单站公网回放 8/8、工作流自测 6/6；独立验收契约 12 项中有 10 项失败。2026-12-05 依次完成 T01（F01/F04）、T02（F02/F03）、T03（F05–F08）、T04（F09/F10）、T05（F11）后，独立契约全部通过；T05 另新增 7 项集成测试（模拟模型 → full，不联网），单独计数不并入 89 项。修复范围与证据见 [docs/FIXES_T01.md](docs/FIXES_T01.md)、[docs/FIXES_T02.md](docs/FIXES_T02.md)、[docs/FIXES_T03.md](docs/FIXES_T03.md)、[docs/FIXES_T04.md](docs/FIXES_T04.md)、[docs/FIXES_T05.md](docs/FIXES_T05.md)。自动化验收通过不代表公网可用性：真实站点仍只验证过 hostize 单站，未做真实模型供应商调用；当前不以站点数量作为目标或门槛。

## 目录与阅读顺序

| 内容 | 入口 |
| --- | --- |
| Agent 接手规则 | [AGENTS.md](AGENTS.md) |
| 后续实施计划及验收条件 | [docs/AGENT_PLAN.md](docs/AGENT_PLAN.md) |
| 用途、参数、依赖、产物和调用约束 | [skills/file-share-training/SKILL.md](skills/file-share-training/SKILL.md) |
| 统一工作流说明 | [training/WORKFLOW.md](training/WORKFLOW.md) |
| 已有实现与命令参考 | [training/README.md](training/README.md) |
| 操作序列与数据库契约 | [training/data_interface.md](training/data_interface.md) |
| 验收报告及 13 项问题 | [training/验收报告_2026-12-04.md](training/验收报告_2026-12-04.md) |
| 机器可读问题清单 | [docs/issues.json](docs/issues.json) |
| 原始分阶段要求 | [todo_training.md](todo_training.md) |

## 安装与本地演示

推荐 Python 3.13，已验证版本为 3.13.14。当前依赖固定为 openpyxl 3.1.5、Playwright 1.65.2；需要安装对应 Chromium。历史验收也验证过另一环境的兼容性，完整信息见验收报告。

```powershell
git clone https://github.com/pengwei3086-oss/skill.git
cd skill
python -m venv .venv
& ./.venv/Scripts/python.exe -m pip install -r training/requirements.txt
& ./.venv/Scripts/python.exe -m playwright install chromium

# 不依赖私人清单或历史库；仅在 127.0.0.1 上运行测试服务。
& ./.venv/Scripts/python.exe -m training.workflow --mode local-demo

# 完整本地验收；当前会因已知契约缺陷返回 7，应阅读报告而非忽略退出码。
& ./.venv/Scripts/python.exe -m training.workflow --mode acceptance
```

macOS/Linux 可把解释器路径换成 `.venv/bin/python`，浏览器系统依赖按 Playwright 官方说明准备。这些平台尚未完成本项目独立验收，不能由 Windows 结果推断全部兼容。

结果写入 `training/output/workflow/<本次ID>/`，包括 `workflow.json`、`workflow.md` 及细项日志。`local-demo` 成功只证明本地集成；不会把公网可用性、独立契约失败或产品发布状态改为通过。

## 供其他 agent 调用

将 `skills/file-share-training/` 复制到自己的 `$CODEX_HOME/skills/`（未设置时通常为 `~/.codex/skills/`），使其可被发现；skill 仍依赖这个仓库的 `training/` 源码。

示例请求：

```text
使用 $file-share-training，project_root 指向此仓库。
先执行 acceptance 并阅读 docs/AGENT_PLAN.md，处理 T01。
不要进行公网操作或隐藏当前失败。交付变更、验证命令和结果说明。
```

也可不安装 skill，直接调用统一入口：

```powershell
# 明确项目路径，从任意目录调用
python <仓库路径>/skills/file-share-training/scripts/run_workflow.py --project-root <仓库路径> --python <解释器路径> --mode local-demo

# 公网回归需要自行提供清单和已验证数据库，并明确授权目标
python -m training.workflow --mode verify --input <清单.xlsx> --db <历史数据库> --only <精确URL>
```

清单至少有 URL 列，支持域名、IP、国家等字段。实际传输应先完成相应问题修复及范围确认。仓库没有附带私人网址清单、历史数据库、真实分享链接或模型凭据。可选模型接口目前主要用于独立 plan，full 训练不自动接入 LLM，详见 T05。

## 后续工作

按 [agent 计划](docs/AGENT_PLAN.md) 先修 P1，再修验收器与数据契约，随后补齐模型规划和并发验证。Step9 以后暂不启动；不自动扩站、不添加管理平台、不把失败测试改成跳过。当前不配置会把已知失败显示为绿色的 CI。

本仓库尚未选择开源许可证；公开可见不等于已授予任意再分发许可。许可证由仓库所有者决定。

# 文件分享训练的验收和调用工作流

统一入口是 `python -m training.workflow`，从项目根目录运行。所有模式生成独立结果目录及 `workflow.json`、`workflow.md`；验收失败以非零退出码返回，并保留每个阶段的日志。

历史结论见 [验收报告](验收报告_2026-12-04.md)，逐项修复见 [FIXES_T01](../docs/FIXES_T01.md)…[FIXES_T05](../docs/FIXES_T05.md) 与 [FIXES_T07](../docs/FIXES_T07.md)。2026-12-05 完成 T01–T05 后，`acceptance` 默认跑 12 组自测（131 项）、独立契约 12 项、工作流自测 6 项，三项计数写入 `workflow.json` 的 `test_totals` 并与发布分母核对。**F12（并发与调用计数）、F13（整文件载入）仍为 open**，因此一次传输成功不等于并发或大文件能力已验证。

## 常用调用

原项目声明的独立解释器为 `<PYTHON_EXECUTABLE>`（实际 Python 3.13.14，Playwright 1.65.2）；本轮也在已有 Google_search 虚拟环境验证了兼容性，但没有改动它的依赖。推荐继续使用独立训练环境。下文用 `$trainingPython` 指定解释器。

```powershell
$trainingPython = "<PYTHON_EXECUTABLE>"

# 本地 12 组自测（原 89 项 + T01–T05 共 42 项）+ 独立验收契约 + 工作流测试 + 可选数据库只读检查
& $trainingPython -m training.workflow --mode acceptance --db training/output/_acceptance/live_full/training.db

# 本地真实 HTTP 收文件、训练、独立程序回放及哈希校验，无公网站点副作用
& $trainingPython -m training.workflow --mode local-demo

# 已训练站点在线回归；历史数据库先做 SQLite backup，全部回写发生在隔离快照
& $trainingPython -m training.workflow --mode verify --db training/output/_acceptance/live_full/training.db --only hostize.com --repeat 1

# 按清单中的精确入口做新的完整训练，结果写入本次 state/training.db
& $trainingPython -m training.workflow --mode train --only https://www.hostize.com

# 单站点无模型回放
& $trainingPython -m training.workflow --mode replay --db training/output/_acceptance/live_full/training.db --only hostize.com
```

`batch` 接受逗号分隔的 `--only`，串行处理、不额外重试；`--input` 可覆盖清单路径；`--output-dir` 可覆盖结果根目录；`--timeout` 是每个子命令的上限。验收默认完整自测（`--suites` 默认含 `browser…stats` 与 `t01…t05`），快速定位可用 `--suites none`，仍执行独立契约及工作流自测，并标注为裁剪验收。

`verify/replay` 必须给数据库及精确目标，先核对受支持版本和真实 `verified` 双次序表。路径、查询参数不按域名合并，域名歧义直接拒绝。公网操作必须有用户给出的范围，默认上传自动生成的测试文本。这个工作流不自动重训失效版本，不将新库覆盖历史库。

## 判定及交接

1. 先运行 acceptance，逐项阅读失败原因及验收报告；问题未修时继续定位，不自动宣布发布通过。
2. 用 local-demo 验证完整集成和 skill 可调用性。临时 HTTP 服务在结束后关闭，保存的本地 URL 不用于之后公网回放。
3. 在明确范围内使用 verify、train、replay 或 batch。每次保留输入来源、工具版本、命令、退出码、运行记录和证据。
4. 汇总 `workflow.json`，在线回归同时读 `report.json`、`report.md` 和 `cases.csv`。分别报告代码验收、离线就绪、本次真实传输结果、失败/阻塞/跳过及未测试事项。
5. 通过后才能按版本、哈希证据审查新次序表进入长期库的事宜，当前不自动合并数据库。验收不设置站点数量门槛。

退出码 0 表示所选操作成功，7 表示测试或传输已执行但有失败，3 表示准备/输入/依赖错误；参数解析错误为 2。局部自测或传输成功时 `product_release_approved` 仍为 false。当前 acceptance 在 131/131、12/12、6/6 全部通过时返回 0；任一阶段失败或分母不一致都会使 `product_release_approved=false`。F12/F13 尚未修复，验收不覆盖并发与整文件载入，不能用验收通过推断这两项。

## Skill 调用

项目携带可分发源包 `skills/file-share-training/`，本机安装位置为用户 Codex skills 目录下的 `file-share-training/`。其他 agent 可以读取该目录的 `SKILL.md`，或在可发现后使用 `$file-share-training` 并提供项目根目录、模式、输入清单、数据库和输出目录。

入口脚本不含原机器路径，从任意目录调用：

```powershell
& <Python绝对路径> <skill目录>/scripts/run_workflow.py --project-root <项目根目录> --python <Python绝对路径> --mode acceptance --db <历史数据库绝对路径> --output-dir <输出目录绝对路径>
```

Skill 依赖本项目 `training/` 源码，不能把仅有 SKILL.md 的目录当作独立浏览器产品。异机先部署源代码并安装运行依赖。GitHub 发布范围见 [PUBLISHING.md](PUBLISHING.md)。

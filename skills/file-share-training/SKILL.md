---
name: file-share-training
description: 验收、测试和调用本项目 training 模块的临时文件分享流程，执行真实上传下载、SHA-256 校验和已验证次序表回放，生成可追溯工作流汇总。用于该项目交接、回归及有明确范围的文件传输；不用于模型微调或任意网站通用爬取。
---

# 文件分享训练与验收

将已筛查网址转为经过文件校验的上传、下载次序表，随后调用无模型回放；也可只进行代码验收和测试。此 skill 是项目能力的调用层，不复制 training 源码。

## 定位与依赖

输入 `project_root`，应包含 `training/workflow.py`、`training/data_interface.md`、`todo_training.md`。当前会话项目可从工作目录定位；异机或安装后的 skill 不内嵌原机器路径，不猜其他项目。

选择装有 openpyxl 和 Playwright 的 Python；浏览器模式还需对应 Chromium。可选模型只用于独立 plan，工作流不调用模型。先检查项目 `training/requirements.txt` 与实际版本；不要为验收擅自升级依赖或下载大组件。接口细节按需读项目 `training/data_interface.md` 和 `training/README.md`，调用方式见 [references/workflow.md](references/workflow.md)。

## 输入和入口

统一入口为 `python -m training.workflow`，从 `project_root` 运行；或从任意目录调用随 skill 安装的 `scripts/run_workflow.py --project-root <目录> --python <解释器> ...`。

| 参数 | 含义 |
| --- | --- |
| `--mode` | `acceptance` 验收；`local-demo` 本地完整演示；`verify` 独立在线回归；`train` 完整训练；`replay` 单站回放；`batch` 串行批量完整训练 |
| `--db` | 历史数据库，verify/replay 必填；只读检查或 SQLite backup 到本次隔离目录，源库不迁移、不回写 |
| `--input` | xlsx 清单；默认项目根目录的筛查结果，按表头识别 |
| `--only` | 逗号分隔精确 URL 或唯一域名；公网操作必填，歧义拒绝。路径、查询参数区分大小写 |
| `--output-dir` | 汇总根目录，每次生成独立时间戳加随机 ID 子目录 |
| `--repeat` / `--seed` | verify 重复次数和可复现测试文件种子，默认 1 / 7 |
| `--suites` | acceptance 的自测组，默认全部 30 组（`browser…stats` + `t01…t23` + `sequence_package`，无 `t12` 套件）；`none` 仍运行独立验收契约测试，仅供快速诊断（返回 `incomplete`/exit 8，不是通过） |
| `--timeout` | 每个子命令超时秒数，默认 300 |

## 执行流程

1. 根据用户意图选模式；“验收”默认 acceptance，“展示完整链路”用 local-demo。先读取 todo 的本轮范围，不以站点数量达标作为要求。
2. 执行工作流，保留真实退出码和报告。acceptance 跑 30 组本地自测（293 项）、`check_acceptance` 独立契约（12 项）和 `check_workflow`（6 项），并把三项实际计数与发布分母核对；若提供 db，再做只读完整性、版本、当前 verified 双次序表检查。
3. 公网操作依据用户已给的站点和测试授权使用 --only，未给范围时先完成不依赖范围的本地验收。默认使用本程序生成的无敏感测试文本，不能拿用户目录里的任意文件上传。
4. verify/replay 先检查精确服务入口和已验证次序表，再在数据库快照运行；train/batch 在隔离状态目录训练，不自动覆盖历史数据库。批次默认串行且不自动反复重传。
5. 读 `workflow.json`、各组日志及独立报告，汇总实现、测试、真实站点结果、问题严重性和建议。失败测试保留失败；不得重跑到通过后删除首次失败，或把部分测试通过说成整体通过。

## 判定与边界

- 2026-12-04 的独立契约发现 13 项问题（见项目 `training/验收报告_2026-12-04.md`）；T01–T11 已修复 F01–F20，以及 R4 实测暴露的 F-08-09（登录模态误判）/ F-08-11（网络异常当成链接失效）。识别到并发或大文件需求时仍要读 `docs/issues.json` 与 FIXES_T06：并发已实测双浏览器 + SQLite 同写，但直链下载默认上限 64MB、只按小探针实测，不宣传大文件能力。
- `verify_all` 的 generated/stale 误判已在 T01 修复（`executable` 显式标志），仍不能只看 ready 或退出码：报告里的 `skipped`/`incomplete` 与失败是不同状态。
- 正常传输成功必须有本次新分享链接、下载字节及 SHA-256 一致和 runs/证据记录。local-demo 成功仅证明本地集成，不能证明公网通用性。
- T05 起 full/upload/download/重训共用 `analyzer.Planner`：有 key 才调用模型，无 key 或预算用尽降级到规则并记录 `planning.source`/`llm_error`；`full` 接受已校验的 `--plan`；**replay 永远不调用模型**。真实模型 smoke 仍需用户给出端点与预算。
- 原始 JSON、SQLite 和截图可能含完整分享 token；只交付汇总、必要证据，不自动上传 output。GitHub 发布前先取得用户给出的仓库网址，再检查待发布清单；此 skill 不授予额外对外上传权限。
- Step9+ 保存时间、地理信息和 URL 安全评估尚不属于当前已实现能力。

## 输出和交接

每次返回 `workflow.json`、`workflow.md` 和日志位置；存在在线或本地回放时还返回 `report.json`、`report.md`、`cases.csv`、隔离数据库、run_id 与校验证据位置。原始证据保持本地。

退出码：0 表示所选操作通过；7 表示已执行但有失败；3 表示输入、依赖或准备错误。JSON 中 `product_release_approved` 仅完整 acceptance 全通过且无裁剪时为 true；任何单次传输成功不等于代码发布批准。

交接时说明模式、精确范围、解释器版本、命令、汇总路径、通过/失败/跳过及未测试事项。其他 agent 调用示例：`使用 $file-share-training，对 project_root 指向的项目进行 acceptance 验收，数据库为用户指定 db，输出至指定目录；随后根据结论运行本地演示并汇总。`

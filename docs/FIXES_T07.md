# T07 交付记录：综合回归与门禁刷新

**日期** 2026-12-05　**基线** HEAD `a0a8f4d`（T01–T05 已提交）　**对应范围** 验收门禁、分母与文档同步　**优先级** 收尾

按 [AGENTS.md](../AGENTS.md) 交接要求编写。T01–T05 记录见 [FIXES_T01.md](FIXES_T01.md)、[FIXES_T02.md](FIXES_T02.md)、[FIXES_T03.md](FIXES_T03.md)、[FIXES_T04.md](FIXES_T04.md)、[FIXES_T05.md](FIXES_T05.md)；历史验收报告未改写。

## 1. 范围与门禁缺口

- **T06（F12/F13）未完成**，两项仍为 `open`：并发只测过模拟 worker，未跑真实多浏览器 + SQLite 同写；`llm_calls` 仍是全局前后差；`_looks_like_html` 与 `direct download` 仍整文件载入。本轮**不标记 fixed，也不宣称并发/资源已验证**。
- **门禁缺口**：`training/workflow.py` 的 `SUITES` 只有 7 套旧自测（89 项）。`check_t01`–`check_t05`（42 项）虽然存在且单独可跑，但 `acceptance` 从不执行它们 —— T01–T05 的修复没有任何自动回归保护。
- 本轮只做「把票测并入门禁 + 分母与文档同步 + 完整回归取证」，不改业务代码，不动 F12/F13。

## 2. 修改内容

| 文件 | 修改 |
| --- | --- |
| `training/workflow.py` | `SUITES` 追加 `t01`–`t05`（默认 12 组）；新增 `EXPECTED_TOTALS = {tests:131, contracts:12, workflow_tests:6}`；新增 `test_counts()` 解析 `[结果] X/Y 通过`、`结果: X/Y 通过`、`[PASS]` 行数与 unittest 的 `Ran N tests`；每个阶段记录 `tests_passed/tests_total`；acceptance 汇总 `test_totals`，完整套件下与发布分母核对，不一致写入 `limitations`（使 `product_release_approved=false`），**不修改阶段状态与退出码**；`workflow.md` 增加分母表 |
| `README.md` | 状态行改为 131/12/6、T01–T05 + T07 完成、F12/F13 open、T06 未开始；安装说明标注验收会清除 `LLM_API_KEY`；后续工作说明本轮不新增 CI，门禁用真实退出码 |
| `training/README.md` | 顶部改为 T07 验收状态（131/12/6 + F12/F13 open）；测试文件清单补 `check_t01`–`check_t05`；自测清单新增第 27 条（42 项票测与 131 分母） |
| `training/WORKFLOW.md` | 头部与判定段改为 131/12/6 口径；12 组自测命令说明；裁剪验收仍标 `incomplete`/不批准发布；F12/F13 未修不因验收通过而推断 |
| `skills/file-share-training/SKILL.md` | `--suites` 说明改为默认 12 组；执行流程写 131/12/6；缺陷段改为「T01–T05 已修 F01–F11，F12/F13 仍 open」；能力段按 T05 更新（full 接受 `--plan`、统一规划器、replay 零模型调用） |
| `docs/AGENT_PLAN.md` | 顶部加 2026-12-05 状态（T01–T05 已完成、T06 未开始、T07 完成、新分母）；基线段注明当前预期为 0；T07 行标注已完成并指向本文件 |
| `docs/issues.json` | 仅给 F12/F13 补显式 `"status": "open"`、`"next_task": "T06"`；F01–F11 保持 `fixed` 不动 |
| `docs/FIXES_T07.md`（新增） | 本文件 |

**未改任何测试文件**：`training/tests/` 下 14 个 `check_*.py` 零改动，没有删除断言、没有 `skip`/`expectedFailure`。门禁只是「多跑」，不是「放宽」。

## 3. 修复前基线

```powershell
python -m training.workflow --mode acceptance
# {"status": "passed", "exit_code": 0, "summary": ".../20261205-150949-c0f9db2d/workflow.json"}
```

分项只有 9 个阶段，票测缺席：

```text
check_browser passed 10  check_planner passed 20  check_executor passed 21
check_downloader passed 11  check_replay passed 12  check_batch passed 6
check_stats passed 9  contracts passed 12  workflow-tests passed 6
合计 [PASS] 行 89；没有 check_t01–check_t05
```

`--mode local-demo` 同样通过（`20261205-151528-81f979bd`）。基线日志与摘要副本：`training/output/t07_baseline/before_acceptance.log`、`before_workflow.json`、`before_local_demo.log`。

## 4. 修复后结果

### 4.1 分母

| 分母 | 修复前 | 修复后 | 来源 |
| --- | --- | --- | --- |
| 自测 | 89（7 组） | **131（12 组）** | 10+20+21+11+12+6+9 + 8+8+5+14+7 |
| 独立契约 | 12 | **12** | `unittest training.tests.check_acceptance` |
| workflow 自测 | 6 | **6** | `unittest training.tests.check_workflow` |
| 合计执行 | 107 | **149** | `workflow.json → test_totals` |

### 4.2 完整验收

本机实测解释器 `C:\Users\P\.workbuddy\binaries\python\versions\3.13.12\python.exe`
（Python 3.13.14，Playwright 1.65.2，openpyxl 3.1.5），与 `workflow.json → python/python_version/environment` 一致。

```powershell
python -m training.workflow --mode acceptance
# {"status": "passed", "exit_code": 0,
#  "summary": ".../20261205-152357-81dd0278/workflow.json"}
```

- 14 个阶段全部 `passed`：`check_browser 10/10`、`check_planner 20/20`、`check_executor 21/21`、
  `check_downloader 11/11`、`check_replay 12/12`、`check_batch 6/6`、`check_stats 9/9`、
  `check_t01 8/8`、`check_t02 8/8`、`check_t03 5/5`、`check_t04 14/14`、`check_t05 7/7`、
  `contracts 12/12`、`workflow-tests 6/6`。
- `test_totals`：`tests 131/131`、`contracts 12/12`、`workflow_tests 6/6` 全部 `match=true`；
  `limitations=[]`；`product_release_approved=true`。
- 退出码 0 来自各阶段真实退出码（各 `check_*.py` 在断言失败时 `return 1`；unittest 失败即非零），
  未修改任何断言或状态映射。

### 4.3 本地演示

```powershell
python -m training.workflow --mode local-demo
# {"status": "passed", "exit_code": 0, "summary": ".../20261205-153039-1d4e3414/workflow.json"}
```

`counts = {cases:1, executed:1, passed:1, failed:0, skipped:0}`，上传与下载均 `succeeded`；
`limitations` 保留 “Local fixture proves integration, not public site availability”，
因此 `product_release_approved=false`（local-demo 本来就不是发布批准）。

### 4.4 门禁不会把缺口显示成绿色（负向对照）

| 场景 | 结果 |
| --- | --- |
| 只跑 `--suites browser`（模拟漏组） | `status=passed`、`exit=0`，但 `product_release_approved=false`，`limitations=['Partial selftest selection; this is not a complete acceptance run']`，`test_totals.tests=10/131 match=false` |
| 分母解析出错（本轮中途版本，`tests 81/131`） | 同上：`status=passed`、`exit=0`，但 `limitations=['Test denominator mismatch (actual/expected): tests 81/131; ...']`、`release=false` —— 这次真实触发过，证明核对分支有效，随后修正解析并重跑 |

即：**少跑不等于通过**，`product_release_approved` 才是发布依据；本轮不新增 CI，
也不写任何“已知失败 → 绿色”的配置。

## 5. 证据路径

| 内容 | 路径 |
| --- | --- |
| 修复前 acceptance | `training/output/workflow/20261205-150949-c0f9db2d/workflow.json` |
| 修复后 acceptance（最终） | `training/output/workflow/20261205-152357-81dd0278/workflow.json`、`workflow.md` 及同目录 14 个 `*.log` |
| 修复前 local-demo | `training/output/workflow/20261205-151528-81f979bd/workflow.json` |
| 修复后 local-demo | `training/output/workflow/20261205-153039-1d4e3414/workflow.json` |
| 裁剪套件负向对照 | `training/output/workflow/20261205-153102-3dfe884e/workflow.json` |
| 分母不一致负向证据 | `training/output/workflow/20261205-151655-41d3eac9/workflow.json`（`release=false`，理由见 §4.4） |
| 前后日志副本 | `training/output/t07_baseline/`（`before_*`、`after_*`、`gate_partial.log`） |

运行产物不入库：`git status` 只显示 7 个改动文件 + 本文件，`training/output/`、数据库、`.xlsx` 均未被跟踪。

## 6. 未完成 / 未测

- **F12（T06）**：任务局部 `llm_calls`、真实多浏览器并发 + SQLite 同写、硬中断恢复 —— 仍 open。
- **F13（T06）**：`_looks_like_html` 与直链下载整包载入、文件大小/磁盘空间上限 —— 仍 open。
- **真实模型供应商 smoke**：仍需要端点、模型名与预算；本轮验收会主动清除 `LLM_API_KEY`，
  全部模型路径仍是注入的假模型。
- **公网覆盖**：仍只有 hostize 单站历史验证；本轮验收不联网。
- 未新增 CI 配置文件；没有把 acceptance 接入任何会自动变绿的流水线。

## 7. 发布状态依据

`README.md` 的发布口径只引用可复核的证据：

- 通过 = `workflow.json` 中 14 个阶段 `passed` + `test_totals` 三项 `match=true` + `limitations=[]`；
- 未完成 = F12/F13 仍 `open`，T06 未开始，文档明确不宣称并发与任意大小文件能力；
- 未批准 = 裁剪套件、分母不一致、local-demo 均写进 `limitations` 并使 `product_release_approved=false`。

## 8. 下一任务依赖

T06（F12/F13）依赖 T03–T05 与本次门禁已就绪；实施时应：

1. 把 `analyzer` 的调用计数改为任务局部（contextvars 或显式计数对象），并与全局总量对账；
2. 用真实本地多浏览器并发跑 `batch --concurrency 2`，验证 SQLite 锁与单任务异常隔离；
3. 文件读取改头部/流式并加上限，同步更新 `data_interface.md` 的“仅小探针实测”声明；
4. 完成后把新测试并入 `training/tests/check_t06.py` 与 `SUITES`，并同步 `EXPECTED_TOTALS` 和本文档提到的三个分母。

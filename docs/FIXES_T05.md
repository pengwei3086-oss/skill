# T05 修复记录：统一规划器接入训练流程

**日期** 2026-12-05　**基线** HEAD `0a11161`（T01–T03 已提交）+ T04 工作区改动　**对应问题** F11　**优先级** P2

按 [AGENTS.md](../AGENTS.md) 交接要求编写。T01–T04 记录见 [FIXES_T01.md](FIXES_T01.md)、[FIXES_T02.md](FIXES_T02.md)、[FIXES_T03.md](FIXES_T03.md)、[FIXES_T04.md](FIXES_T04.md)；旧验收报告未改写。

## 1. 问题与目标

- **F11** `train_upload` / `_train_download` 调用 `plan_upload` / `plan_download` 时**不传 `llm_call`**，只走规则；`--mode plan` 生成的 JSON 只有 `execute` 接受，`full` 明确拒绝 `--plan`；`download` 与重训同样不调用模型。规则应对不了的站点无法用一条 `full` 命令完成训练。

目标：把「模型调用（含预算）→ 结构校验 → 规则降级」统一到 `analyzer.Planner`，注入 `train_upload` / `train_download`；`full` 接受已校验计划；回放保持零模型调用；非法响应不执行、超预算降级并记录原因。

## 2. 修改内容

| 文件 | 修改 |
| --- | --- |
| `training/analyzer.py` | 新增 `Planner`：`from_config()`（无 key 时 `llm_call=None`）/ `rules_only()` / `describe()` / `plan_upload` / `plan_download`；`plan_upload`、`plan_download` 增加 `rounds`（1-3）与有限轮循环，失败原因作为下一轮 `last_failure`，预算错误立即停止；`PlanOutcome` 增加 `llm_rounds` 并写入 `to_dict()` |
| `training/executor.py` | `train_upload(..., planner=None)`、`_train_download(..., planner=None)`：`None` 时按配置构建，显式可传 `Planner.rules_only()`；未给定次序表时统一走 `planner.plan_*`，结果新增 `planning` 段（来源、轮数、llm_error、调用数、预算拒绝、候选数）；传入 `sequence` 时标注 `source=external` |
| `training/train.py` | `execute` / `full` 构建 `Planner.from_config(plan_rounds=...)`，统一 `budget.configure(...)`，并把 planner 传给上传与下载（含批量 full）；`download` 同样接入；`full` **不再拒绝 `--plan`**；`--plan-rounds`（1-3，默认 2）；`_load_plan_file` 增加 `seq.problems()` 校验；`train_one` 规划模式也传轮数 |
| `training/tests/check_t05.py`（新增） | 7 项集成测试，见 §4 |
| `training/data_interface.md` | 新增 §13.1 统一规划器（注入方式、有限轮、预算、`planning` 字段、回放不用模型）；§14/§15 签名补 `planner`；下载流程注明走统一规划器 |
| `training/README.md` | 模式表标注 execute/full/download 使用统一规划器；`--plan-rounds` 参数；LLM 章节说明训练流程接入与回放零调用；加 check_t05 命令 |
| `README.md` | 状态行更新为 T01–T05，注明 T05 新增 7 项单独计数、未做真实供应商调用 |
| `docs/issues.json` | F11 → `status: fixed`、`fixed_by: T05 (2026-12-05)` |

## 3. 基线复现（修复前）

HEAD 版本的代码证据（`training/output/t05_baseline/before_code_evidence.txt`）：

```text
=== HEAD 版本：train_upload 规划不传 llm_call ===
1603:            plan_outcome = plan_upload(
1604-                site_url=entry, domain=domain, snapshot=snapshot, session=session,
1605-            )

=== HEAD 版本：_train_download 规划不传 llm_call ===
2089:        outcome = plan_download(
2090-            site_url=entry, domain=domain, snapshot=snapshot, share_url=share,
2091-        )

=== HEAD 版本：full 拒绝 --plan ===
1255:    if with_download and args.plan_path:
1256-        raise InputError(
1257-            "--plan 只执行已有上传次序表，不能同时做下载校验",
```

运行时复现（同目录 `before_full_plan.log`，在 HEAD 的临时 worktree 中执行）：

```
python -m training.train --mode full --plan <plan.json> --output-dir <tmp>
[错误] --plan 只执行已有上传次序表，不能同时做下载校验
提示: 完整流程请用 --mode full --url <站点>
```

## 4. 修复后结果

### 4.1 T05 集成测试（模拟模型，不联网）

```powershell
python -m training.tests.check_t05
# [结果] 7/7 通过
```

| 用例 | 验证点 |
| --- | --- |
| 模拟模型 → full 端到端 | 上传与下载计划均 `source=llm`；两次调用；哈希通过；库内两条次序表 `source=llm` |
| full 接受已校验计划 | `--plan` + `--mode full` 通过；上传 `source=external`，下载按分享页用规则重规划 |
| 非法模型响应降级 | 两轮均被 `validate_plan` 拒绝（`eval_js` 不在白名单）；降级规则；`llm_rounds=2`；入库来源 `rule` |
| 预算超限降级 | `--llm-max-calls 1`：上传用模型，下载被预算拒绝并降级；`budget_rejected=1`、`llm_error` 含“预算” |
| 无 key 走规则 | `model_enabled=false`，上传/下载均 `source=rule`，调用数 0 |
| 回放不调用模型 | 启用模型并把调用桩换成抛错函数：回放上传/下载仍成功，调用数 0 |
| 重训走统一规划器 | `run_mode=retrain_upload` 走模型，`source=llm`，新版本 `is_current=false`（不抢指针） |

### 4.2 契约与回归

| 项目 | 结果 |
| --- | --- |
| 独立契约 `python -m unittest training.tests.check_acceptance` | **12/12 OK**（未回归） |
| 原有自测 | browser 10 + planner 20 + executor 21 + downloader 11 + replay 12 + batch 6 + stats 9 = **89/89** |
| T01–T04 正反例 | 8/8、8/8、5/5、14/14 |
| workflow 自测 | **6/6** |

### 4.3 完整验收与本地演示

```powershell
python -m training.workflow --mode acceptance
# {"status": "passed", "exit_code": 0, ...}
python -m training.workflow --mode local-demo
# {"status": "passed", "exit_code": 0, ...}
```

证据：`training/output/workflow/20261205-142002-be405c96/workflow.json`（acceptance，
分项 89/89、contracts 12/12、workflow-tests 6/6）、
`training/output/workflow/20261205-142534-49239cb8/workflow.json`（local-demo）。
T05 基线证据在 `training/output/t05_baseline/`。运行产物不入库。

## 5. 行为变化与边界

- **默认规划器**：`train_upload` / `train_download` 不传 `planner` 时会按环境变量构建；
  设置了 `LLM_API_KEY` 就会在每个真实训练里最多调用 1-3 次模型。要强制规则请传
  `Planner.rules_only()` 或清空 key。预算仍由 `--llm-max-calls` / `LLM_MAX_CALLS` 控制。
- **`planning` 新字段**：上传/下载结果都带 `planning.source / llm_rounds / llm_error /
  llm_calls / budget_rejected / model_enabled`；`run_summary.json` 可直接核对来源，
  不再需要猜 `sequence.source`。
- **`full` + `--plan`**：上传阶段执行给定计划，下载阶段仍从真实分享页重新规划；
  `--plan` 文件在加载时先过版本与结构校验，非法计划直接退出 3。
- **多轮只作用于规划**：轮数上限 3；预算错误立即停止；不会在失败后自动重跑上传动作，
  避免重复提交文件。
- **未改**：真实供应商 smoke（需用户提供端点与预算）；模型时延/费用统计；T06 的
  并发调用计数与资源边界。

## 6. 没有修改的测试

**`training/tests/check_acceptance.py` 一字未改**，既有 12 项断言原样保留。原有
`check_browser/planner/executor/downloader/replay/batch/stats` 与 `check_t01`–`check_t04`
均未改动。新增测试只放在 `training/tests/check_t05.py`，**没有加入 workflow acceptance 的
89 项分母**；验收输出仍报 89/89 与 6/6，T05 单独报 7/7。

## 7. 交接与下一步

- 本次仅完成 T05；**未提交、未推送**（需用户授权）。
- 下一任务：**T06（F12、F13）**，依赖 T03–T05 已满足。T06 会改 `batch.py`、`budget.py`、
  `analyzer.py`、`stats.py`、`executor.py`，重点是把 `llm_calls` 从全局前后差改为任务局部计数、
  验证真实多浏览器并发与 SQLite 锁、文件流式读取与大小上限。
- 真实模型 smoke 等用户提供端点、模型名与预算后再做；本轮全部使用注入的假模型，
  无外网、无费用。

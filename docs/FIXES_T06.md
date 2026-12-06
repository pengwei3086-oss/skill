# T06 交付记录：并发/调用计数与文件读取边界

**日期** 2026-12-06　**基线** HEAD `0ac3d34`（T01–T07 已提交）　**对应问题** F12、F13　**优先级** P2/P3

按 [AGENTS.md](../AGENTS.md) 交接要求编写。T01–T05 记录见 [FIXES_T01.md](FIXES_T01.md)…[FIXES_T05.md](FIXES_T05.md)，门禁记录见 [FIXES_T07.md](FIXES_T07.md)；历史验收报告未改写。

## 1. 问题与目标

- **F12**：并发 selftest 只用了模拟 worker，没有真实多浏览器 + SQLite 同写；`train` 的单站 `llm_calls` 由**全局前后差**计算，并行时会互相计入；硬中断恢复只有串行覆盖。
- **F13**：`_looks_like_html` 名为“只读前 512 字节”，实际先 `read_bytes()` 读全文件；直链下载 `response.body()` 整包载入、`write_bytes` 一次落盘，没有大小与磁盘空间限制。

目标：把单站调用计数改成任务局部并与全局对账；用本地 FixtureServer 真实跑双浏览器并发 + SQLite 同写；硬中断保留已完成项、锁可恢复、会话全关；文件读取只碰头部，直链下载受限流式并声明“仅小探针实测”。

## 2. 修改内容

| 文件 | 修改 |
| --- | --- |
| `training/analyzer.py` | 新增 `TaskLLMCounts` + `ContextVar` + `llm_task_counts()` / `current_llm_counts()`；`_count()` 同时记全局与**当前任务**；嵌套计数器在退出时把增量汇入父级，因此“站点 = 上传 + 下载”“全局 = 各站点之和”都不重复计入 |
| `training/executor.py` | `train_upload` / `_train_download` 的 `planning.llm_calls`、`budget_rejected` 改用 `llm_task_counts()`，不再取全局前后差。F13：`_looks_like_html` 改为 `open().read(512)`；`download_direct` 拆成 `_ensure_download_room` / `_write_chunks` / `_stream_chunks`：Content-Length 早拒、实际字节复检、磁盘余量（文件大小 + 16MB）、`.part` 临时文件 + 分块写 + 原子改名，拒绝时删除临时文件；真实会话走带 Cookie 的 `urllib` 流式 GET，测试假 response 仍走 `body()` 分块（既有断言不变）。字节上限读取抽成 `_read_byte_limit()`：未设置/空串/非法/负数回落 64MB（非法与负数告警），`"0"`=不限，正整数原值；仍保留常量 `MAX_DIRECT_DOWNLOAD_BYTES` |
| `training/train.py` | 批量 plan/full 的 worker 用 `llm_task_counts()` 统计并**按站累计重试**；批次结束用 `_llm_accounting()` 对账“全局增量 vs 站点计数之和”，写入 `batch_summary.json`、`batches.options` 与 `batch_stats.json`；控制台打印 `[对账]` 行 |
| `training/stats.py` | `model.calls_source` 改为“每站任务局部计数，重试按站累计”；新增 `model.accounting`，Markdown 输出对账结果 |
| `training/workflow.py` | `SUITES` 追加 `t06`；`EXPECTED_TOTALS.tests` 131 → **152**；`test_counts` 无结果行时用 `[PASS] + [FAIL]` 作分母（T07 顺手项 2）；裁剪套件 / 分母不符映射为 `incomplete`（exit 8），与 T03 退出码语义统一（T07 顺手项 1） |
| `training/tests/upload_server.py` | 测试夹具新增 `?as=html`：把上传内容按 `text/html`、无 attachment 提供，用于验证“流式下载 × 受信 HTML”的交互；既有路由与断言不受影响 |
| `training/tests/check_t06.py`（新增） | 21 项正反例，见 §4（14 项并发/文件边界 + 7 项字节上限环境变量） |
| `training/data_interface.md` | §15 下载流程补流式读取、64MB 上限、16MB 预留、`.part` 原子落盘；边界声明“默认上限 64MB、只按小探针实测” |
| `README.md` / `training/README.md` / `training/WORKFLOW.md` | 分母 152/12/6、13 组自测、F12/F13 已修、裁剪返回 `incomplete` |
| `skills/file-share-training/SKILL.md`、`references/workflow.md` | 13 组/152 项；裁剪验收 exit 8 不是通过；F12/F13 状态与“大文件不宣传” |
| `docs/AGENT_PLAN.md` | 2026-12-06 状态、T06 行标注已完成 |
| `docs/issues.json` | F12、F13 → `status: fixed`、`fixed_by: T06 (2026-12-06)`，去掉 `next_task` |
| `docs/FIXES_T06.md`（新增） | 本文件 |

## 3. 修复前基线（已留证）

`training/output/t06_baseline/before_code_evidence.txt`（`git show 0ac3d34`）：

```text
def _looks_like_html(path: Path) -> bool:
846:        head = path.read_bytes()[:512].lstrip().lower()      # 整文件载入
974:    body = response.body()                                   # 直链整包
990:    target.write_bytes(body)                                 # 一次写盘，无上限/无空间检查
644:            before = llm_stats()                             # 单站 = 全局前后差
673:                    "llm_calls": max(0, after["calls"] - before["calls"]),
EXPECTED_TOTALS = {"tests": 131, ...}                        # 没有 t06
elif any(s["status"] == "incomplete" ...): exit_code = 8     # 裁剪运行仍可返回 0
```

修复前完整验收为 12 组 **131/131** + 契约 12/12 + workflow 6/6（T07 证据
`training/output/workflow/20261205-152357-81dd0278/`），F12/F13 为 open。

## 4. 修复后结果

### 4.1 新增测试 `check_t06`（21/21）

```powershell
python -m training.tests.check_t06
# [结果] 21/21 通过
```

| 用例 | 验证点 |
| --- | --- |
| F12 并发任务局部计数 | 4 线程各 1–4 次调用：各任务计数精确，全局 10 = 各任务之和 |
| F12 嵌套计数不重复 | 上传 1 + 下载 2 → 站点 3、全局 3 |
| F12 真实多浏览器并发批量 | FixtureServer 两站 `full --batch --concurrency 2`：均 downloaded、批次 completed、两个 SessionManager 生命周期重叠、`sessions_alive=0`、调用对账 0=0（`batch_summary.json` 与 `batch_stats.json` 均 `calls_match=true`） |
| F12 单任务异常隔离 | 中间项 `RuntimeError` → `failed/UNEXPECTED_ERROR`，其余两项 planned，批次 partial |
| F12 硬中断保留已完成项 | `KeyboardInterrupt` 向上抛；已完成项 planned、当前项 running、未跑项 pending、批次 interrupted；恢复时跳过已完成项 |
| F12 SQLite 并发写与锁恢复 | 4 线程各写 5 次无异常；外部 `BEGIN EXCLUSIVE` 期间写入等待 0.68s 后成功，不丢项 |
| F13 HTML 探测只读头部 | 8MB HTML 文件判定为 True、4MB 二进制为 False，且 `Path.read_bytes` 被置为抛错仍未触发 |
| F13 直链超限早拒 | 2MB 文件 + 512KB 上限：按 Content-Length 在读取前拒绝，目录无残留 |
| F13 无长度声明按实际拦截 | 600KB 响应（无 Content-Length）+ 512KB 上限：按实际字节拒绝 |
| F13 磁盘余量预检 | 可用 1MB、需要 300KB + 16MB 预留 → 拒绝 |
| F13 分块落盘 | `Path.write_bytes` 被置为抛错仍成功；内容一致、无 `.part` 残留 |
| F09 流式路径受信 HTML | 流式下载时受信 HTML 原文件按哈希通过；无受信哈希的 HTML 被拒且目录无残留 |
| 门禁：裁剪套件映射 incomplete | `--suites none` → 状态 incomplete、exit 8、release=false |
| 门禁：FAIL 计入分母 | 无结果行时 2 PASS + 1 FAIL → 2/3；有结果行时以结果行为准 |

### 4.2 完整验收与本地演示

```powershell
python -m training.workflow --mode acceptance
# {"status": "passed", "exit_code": 0,
#  "summary": ".../20261206-125726-2be6c5ef/workflow.json"}

python -m training.workflow --mode local-demo
# {"status": "passed", "exit_code": 0,
#  "summary": ".../20261206-130426-5ff76cf7/workflow.json"}
```

| 项目 | 修复前 | 修复后 |
| --- | --- | --- |
| 自测组 | 12 | **13** |
| 自测项 | 131 | **152**（131 + 21） |
| 独立契约 | 12/12 | **12/12** |
| workflow 自测 | 6/6 | **6/6** |
| acceptance 阶段 | 14 | **15，全部 passed** |
| `test_totals` | 131/12/6 | **152/12/6，三项 match=true**、`limitations=[]`、`release=true` |
| 裁剪 `--suites none` | exit 0（`status=passed`） | **exit 8（`status=incomplete`, `release=false`）** |

分项：browser 10、planner 20、executor 21、downloader 11、replay 12、batch 6、stats 9、
t01 8、t02 8、t03 5、t04 14、t05 7、**t06 21**、contracts 12、workflow-tests 6。

### 4.3 并发与流式证据

- 并发：`training/output/workflow/20261206-125726-2be6c5ef/check_t06.log`
  含“2 站并发完成上传+下载；浏览器重叠 1 对；会话全部关闭；调用对账 0=0”。
  该用例在进程内替换 `SessionManager` 记录创建/关闭时间，断言两个浏览器生命周期有重叠，
  并检查每个 manager 的 `sessions_alive == 0`，不是靠“跑得快”推断并发。
- 对账字段：同一用例生成批次的 `batch_summary.json → llm_accounting`
  （`global_calls_delta`、`task_calls_sum`、`calls_match`）与 `batch_stats.json → model.accounting`。
- 流式/上限：`check_t06.log` 中记录“Content-Length 早拒 2MB/512KB”、
  “无长度声明按实际拦截 600KB/512KB”、“磁盘 1MB 拒绝”、“80KB 分块落盘、无 .part 残留”、
  “流式路径受信 HTML 通过 / 不受信 HTML 被拒”。
- 门禁：`training/output/workflow/20261206-115230-3585affe/workflow.json`
  （`incomplete`、exit 8、`test_totals.tests 0/152`）。

### 4.5 字节上限环境变量边界（P3 补丁，2026-12-06）

**问题**：`MAX_DIRECT_DOWNLOAD_BYTES = max(0, int(os.environ.get(...) or 0))`

- `TRAIN_MAX_DOWNLOAD_BYTES=abc` → import 抛 `ValueError`，**所有模式**起不来；
- 空串被 `or 0` 当成 0 → **静默关闭下载上限**，与 F13 要加限制的方向相反。

**修复**：新增 `executor._read_byte_limit(name, default)`，常量改为
`MAX_DIRECT_DOWNLOAD_BYTES = _read_byte_limit(DOWNLOAD_LIMIT_ENV, DEFAULT_MAX_DIRECT_DOWNLOAD_BYTES)`
（默认常量 64MB，名称与语义保持不变，`tests` 里的 patch 目标不受影响）。

| 环境值 | 结果 |
| --- | --- |
| 未设置 / 空串 / 纯空白 | 默认 64MB，无告警 |
| 非整数（`abc`） | 默认 64MB + stderr 告警 |
| 负数（`-5`） | 默认 64MB + stderr 告警 |
| `"0"` | 0 = 不限 |
| 正整数（`1048576`） | 原值 |

`check_t06` 因此增加 7 项（六种取值各一项 + 子进程 import 一项，`TRAIN_MAX_DOWNLOAD_BYTES=abc`
时 `python -c "import training.executor"` 退出码 0、常量为 67108864、stderr 有告警），
原有 14 项不改；分母相应变为 131 + 21 = **152**。

## 5. 行为变化与边界

- **调用计数**：站点数字现在来自任务局部计数器（contextvars），并发与重试都不会串账；
  全局仍保留进程级计数用于对账。超出任务边界的调用会让 `calls_match=false` 并写进统计，
  不会被静默摊到某个站点。
- **直链下载**：真实浏览器会话改用带 Cookie 的 `urllib` 流式读取（支持 `TRAIN_PROXY`），
  UA/Referer 从当前页面取；测试里的假 response 仍走 `body()` 分块路径。
  **默认上限 64MB**（`TRAIN_MAX_DOWNLOAD_BYTES` 可覆盖），落盘前要求 16MB 预留。
  该路径尚未对真实公网站点做 smoke，行为变化只在本地 FixtureServer 验证过。
- **HTML 探测**：只读 512 字节；合法 HTML 原文件仍按哈希通过（F09 不变）。
- **门禁**：裁剪套件 / 分母不符现在返回 8（`incomplete`），阶段失败仍为 7；不再出现
  “少跑一半测试但 exit 0”的情况。
- **未做**：断点续传；真实公网大文件；真实模型供应商计费对账；checkpoint 写入仍是
  `execute_batch` 内串行加锁（数据库并发写已实测，但 JSON 检查点没有多线程同写）。

## 6. 没有修改的测试

`training/tests/check_acceptance.py` **一字未改**（12 项断言原样保留），既有
`check_browser/planner/executor/downloader/replay/batch/stats` 与 `check_t01`–`check_t05`、
`check_workflow` 均未改动。新增测试只在 `training/tests/check_t06.py`，没有 `skip`、
没有 `expectedFailure`、没有放宽任何断言。

## 7. 下一任务

F01–F13 已全部 fixed。后续若要接 Step9（保存时间验证）或公网扩量：

1. 直链下载的 `urllib` 路径先在明确授权的单站做一次 smoke（含代理与 301/302 跳转），
   确认与 Playwright 会话 Cookie 语义一致；
2. 真实模型供应商 smoke 仍需端点、模型名与预算，并用 `batch_stats.json → model.accounting`
   核对账单；
3. 大文件能力要单独立项（断点续传、分片校验、磁盘配额），不要用本次 64MB 上限冒充。

# T04 修复记录：文件类型与版本契约

**日期** 2026-12-05　**基线 commit** `0a11161`（T01–T03 已合并）　**对应问题** F09、F10　**优先级** P2

按 [AGENTS.md](../AGENTS.md) 交接要求编写。T01–T03 记录见 [FIXES_T01.md](FIXES_T01.md)、[FIXES_T02.md](FIXES_T02.md)、[FIXES_T03.md](FIXES_T03.md)；旧验收报告未改写。

## 1. 问题与目标

- **F09** `verify_file` 在比较哈希前一律拒绝 HTML，原文件本身就是合法 HTML 时，即使字节与 SHA-256 完全一致仍判失败；直链下载的 `text/html` 也无条件拒绝。
- **F10** `OperationSequence.problems` 不检查 `schema_version`，999 版本按 v2 语义被静默接受；库内加载路径也只信数据库列。

目标：**先验哈希、再谈类型**；合法 HTML 按原文件哈希通过，错误页/缺哈希仍失败。未知版本在解析、库内加载、回放、执行、入库五处都拒绝。

## 2. 修改内容

| 文件 | 修改 |
| --- | --- |
| `training/models.py` | 新增 `SUPPORTED_SCHEMA_VERSIONS=(2)` 与 `UnsupportedSchemaVersion`；`from_dict` 先校验版本（含非整数/字符串），未知版本在解析阶段抛出；`problems()` 增加版本检查，直接构造的 999 也会被拒绝 |
| `training/executor.py` | `verify_file` 改为先算 SHA-256，再做字节/哈希判定；`is_html` 降级为诊断标记，仅在哈希不符时附加说明。`download_direct` 增加 `expected_sha256` 参数：`text/html` 只有与受信原哈希精确匹配时才落盘，否则仍按落地页拒绝；`download` 动作传入 `ORIGINAL_SHA256` |
| `training/store.py` | `_row_to_sequence` 捕获 `UnsupportedSchemaVersion` 并转成 `PlanValidationError`；校验数据库列与 JSON 体版本一致，避免只改列或只改 JSON 绕过检查 |
| `training/replay.py` | 库内加载分支增加 `seq.problems()` 校验，与 JSON 路径一致；版本/结构非法时抛 `PlanValidationError`，不进入执行 |
| `training/tests/check_t04.py`（新增） | 14 个正反例：HTML 匹配/错误页/同尺寸错内容/缺哈希/字节不符、普通文件、直链受信 HTML；999/1/0/-1、字符串/列表版本、JSON 解析、回放加载、库内列/体不一致、入库与执行拒绝、v2 正常往返 |
| `training/data_interface.md` | `schema_version` 字段说明、`INVALID_FILE` 定义、下载与校验流程、`verification` 字段；新增 §7.1 版本兼容（四层拒绝点） |
| `training/README.md` | 校验规则改为“先验哈希、HTML 按哈希判定” |
| `README.md` | 状态行更新为独立契约 12/12、自测 89/89、工作流 6/6，并保留公网覆盖有限的说明 |
| `docs/issues.json` | F09、F10 标记 `status: fixed`、`fixed_by: T04 (2026-12-05)` |

## 3. 复现与基线证据

复现命令（项目根目录）：

```powershell
python -m unittest training.tests.check_acceptance.AcceptanceContracts.test_matching_html_artifact_is_valid_file `
    training.tests.check_acceptance.AcceptanceContracts.test_unknown_schema_version_rejected -v
```

修复前输出（完整日志 `training/output/t04_baseline/before_two_tests.log`）：

```
FAIL: test_matching_html_artifact_is_valid_file
AssertionError: False is not true : ['下载内容是 HTML 页面，不是文件']

FAIL: test_unknown_schema_version_rejected
AssertionError: [] is not true : Future schema must not silently execute under v2 semantics

Ran 2 tests ... FAILED (failures=2)
```

全量契约基线（`training/output/t04_baseline/before_contracts.log`）：`Ran 12 tests ... FAILED (failures=2)`。

## 4. 修复后结果

### 4.1 独立契约（目标 12/12）

```powershell
python -m unittest training.tests.check_acceptance -v
# Ran 12 tests ... OK
```

本次转绿：

- `test_matching_html_artifact_is_valid_file`（F09）
- `test_unknown_schema_version_rejected`（F10）

### 4.2 T04 正反例

```powershell
python -m training.tests.check_t04
# [结果] 14/14 通过
```

关键断言：

- 原文件 HTML + 字节/SHA-256 匹配 → `ok=True`，`is_html=True` 仅作诊断；
- HTML 错误页（哈希不符）→ 失败，原因注明 SHA-256 不一致且内容是 HTML；
- 同尺寸不同内容 → 哈希拦下；缺期望 SHA-256 → 失败；字节不符 → 失败；
- 直链 `text/html`：受信哈希匹配才落盘，错哈希/无哈希仍拒绝；
- 版本：999/1/0/-1 与 `"abc"`/列表在 `from_dict/from_json` 阶段抛出；库列 999、JSON 体 999、二者不一致均拒绝加载；`save_sequence`、`execute_sequence`、回放加载均在动作前拒绝；v2 往返正常。

### 4.3 原有自测（89/89 不回归）

| 套件 | 结果 |
| --- | --- |
| check_browser | 10/10 |
| check_planner | 20/20 |
| check_executor | 21/21 |
| check_downloader | 11/11 |
| check_replay | 12/12 |
| check_batch | 6/6 |
| check_stats | 9/9 |
| 合计 | **89/89** |

另跑 T01/T02/T03 正反例：8/8、8/8、5/5，均通过。

### 4.4 完整 workflow acceptance

```powershell
python -m training.workflow --mode acceptance
# {"status": "passed", "exit_code": 0, ...}
```

| 阶段 | 结果 |
| --- | --- |
| browser / planner / executor / downloader / replay / batch / stats | 10+20+21+11+12+6+9 = **89/89** |
| contracts | **12/12**（`Ran 12 tests ... OK`） |
| workflow-tests | **6/6**（`Ran 6 tests ... OK`） |
| 总体 | `status=passed, exit=0` |

证据目录：`training/output/workflow/20261205-133923-ef99f7e9/workflow.json` 及同目录各 `*.log`；T04 基线/结果日志在 `training/output/t04_baseline/`。运行产物不入库。

### 4.5 本地演示

```powershell
python -m training.workflow --mode local-demo
# {"status": "passed", "exit_code": 0, ...}
```

证据：`training/output/workflow/20261205-134607-71f0f1f2/workflow.json`。上传/下载仍走文本探针，哈希一致，F09 改动未影响正常路径。

## 5. 行为变化与边界

- **HTML 不再是独立否决条件**：`verify_file` 以哈希为唯一正确性依据；`is_html` 仍返回，供报告与错误措辞使用。下游若曾用 `is_html` 判断成败，应改用 `ok`。
- **直链下载的例外收窄**：只有调用方提供 `ORIGINAL_SHA256` 且响应体哈希精确匹配，`text/html` 才落盘。落地页、登录页、错误页仍被拒绝。
- **未知版本一律拒绝，不提供隐式迁移**：`schema_version != 2` 的 JSON 无法解析成对象。Step1 旧库继续由显式迁移函数转换，不依赖“按 v2 猜”。
- **库内版本双重校验**：数据库列与 `steps_json` 体不一致即报错；直接改列或改 JSON 都不能绕过。
- **未改**：`_looks_like_html` 仍读整文件（F13 范围）；报告原子写、run_dir 同秒冲突（T07 前的加固项）不在本次范围。

## 6. 没有修改的测试

**`training/tests/check_acceptance.py` 一字未改**：没有删除、放宽或新增断言，没有 `skip`/`expectedFailure`。其余既有 `check_*.py` 也未改动；新增测试只放在独立文件 `training/tests/check_t04.py`，不改动任何既有测试的分母或判定。

## 7. 交接与下一步

- 本次仅完成 T04；**未提交、未推送**（需用户授权）。
- 下一任务：**T05（F11，完整训练接入统一规划器）**，依赖 T01–T04 已满足。T05 会改 `analyzer.py`、`executor.py`、`train.py`，需保持回放不调用模型、预算与计划校验不退化。
- T06（F12/F13）可在 T05 后独立推进；T07 再统一刷新发布状态与 CI。

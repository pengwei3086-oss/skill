# T03 修复记录：验收统计、退出码与只读流程

**日期** 2026-12-05　**基线 commit** `a2c5202`　**对应问题** F05、F06、F07、F08　**优先级** P2

按 [AGENTS.md](../AGENTS.md) 交接要求编写。T01/T02 记录见 [FIXES_T01.md](FIXES_T01.md)、[FIXES_T02.md](FIXES_T02.md)；旧验收报告未改写。

## 1. 问题与目标

- **F05** 覆盖率用含 `repeat` 的执行次数除清单 URL 数，一站重复两次可得 200%。
- **F06** 离线 JSON/Markdown 只统计 3 个静态检查，CSV 却写 8 项并把未执行网络项计入分母，三种导出互相矛盾。
- **F07** `main` 仅按 `counts.failed` 决定退出码；全跳过、零执行、offline blocked 都返回 0，自动门禁会误当验收成功。
- **F08** 验收器宣称输入不改动，却调用 `store.init_db`，离线也会迁移旧库/覆写 `schema_meta`；在线直接写源库。

目标：覆盖率按独立 URL；三种导出同分母；明确 passed/failed/incomplete 三态与非零门禁；离线只读、在线快照隔离。

## 2. 修改内容

| 文件 | 修改 |
| --- | --- |
| `training/verify_all.py` | 检查项增加 `executed` 标记，新增 `visible_checks()` 作为 CSV/JSON/Markdown/汇总的唯一口径；未执行项补位但不进分母、不算失败；覆盖率改为独立 URL；`by_url` 按 URL 聚合（含 `attempts`/`repeats`）；CSV 增加 `repeat` 列并使用同一分母；新增 `EXIT_INCOMPLETE=8` 与 passed/failed/incomplete 状态；`main` 在无执行/无通过/有阻塞时返回 8；离线不再 `init_db`，改为只读校验 schema（缺表返回 3）；在线用 SQLite backup 生成 `runs/<id>/db_snapshot.sqlite` 并在副本上回放；报告记录源库指纹与快照路径 |
| `training/workflow.py` | verify 阶段的退出码 8 映射为 `incomplete`；总状态区分 passed/incomplete/failed，incomplete 不批准发布 |
| `training/README.md` | §17 更新统计公式、三态退出码、源库保护与快照隔离；标注旧报告口径不可混用 |
| `README.md` | 状态行更新为 T01–T03 后仍有 2 项契约失败 |
| `docs/issues.json` | F05–F08 标记 `status: fixed`、`fixed_by: T03` |
| `training/tests/check_t03.py`（新增） | 正反例：repeat 不抬高覆盖率、三导出同分母、全跳过/阻塞非 0、离线不改源库且缺表不建表、在线快照隔离 |

## 3. 验证

### 3.1 契约测试（12 项）

```powershell
python -m unittest training.tests.check_acceptance -v
# T02 后：FAILED (failures=6)
# T03 后：FAILED (failures=2)
# 本次转绿：
#   test_coverage_counts_unique_urls_not_repeat_attempts      (F05)
#   test_offline_csv_and_json_use_same_check_denominator      (F06)
#   test_no_ready_cases_must_not_return_success               (F07)
#   test_offline_verification_does_not_mutate_source_database (F08)
```

### 3.2 T03 正反例

```powershell
python -m training.tests.check_t03
# [结果] 5/5 通过
#  repeat=2 → 覆盖率仍 1.0；同 URL 两次只算 1 个独立 URL
#  CSV/JSON/Markdown 同为 3/3；未执行项不进分母
#  全跳过=8、阻塞=8；缺表离线=3 且不建表
#  离线前后源库 SHA-256 相同；快照写入不污染源库
```

### 3.3 完整验收

```powershell
python -m training.workflow --mode acceptance
# exit 7（预期：仍有 2 项 T04 契约失败）
```

分项（`training/output/workflow/20261205-115227-1113d64b/workflow.json`）：

| 阶段 | 结果 |
| --- | --- |
| browser / planner / executor / downloader / replay / batch / stats | 10+20+21+11+12+6+9 = **89/89 通过** |
| contracts | **2 项失败**（由 6 项降至 2 项） |
| workflow-tests | 6/6 通过 |
| 总体 | `status=failed, exit=7`，未宣称通过 |

仍失败的 2 项（T04，本次未动）：

```
test_matching_html_artifact_is_valid_file  (F09)
test_unknown_schema_version_rejected       (F10)
```

## 4. 行为变化与边界

- **`--offline` 不再返回 0**：它只做静态预检、不执行回放，状态为 `incomplete`、退出码 8。这是故意的：静态检查不能当验收结论。
- **在线写的是快照，不是源库**：`runs`/`artifacts` 写入 `runs/<id>/db_snapshot.sqlite`；要查本次回放的数据库记录，需要打开该快照，而不是 `--db` 指向的源库。报告里 `reproducible.db_path` 是源库，`db_snapshot` 是工作副本。
- **CSV 列有变化**：新增 `repeat` 列；`checks_total` 现在是"已执行检查项"，不再是固定 8。下游若按固定 8 解析需要更新。
- **`by_url` 改为按 URL 聚合**：`--repeat` 只增加 `attempts`，不新增行。
- **退出码新增 8**：`0`（通过，或仅业务允许的跳过）、`7`（失败）、`8`（未充分测试）、`3`（输入不可用）。workflow 已同步区分 incomplete。
- 未做：报告原子写、run_dir 同秒冲突、重复上传探针唯一性（属后续加固，不在这四个问题内）。

## 5. 复现与证据

```powershell
python -m unittest training.tests.check_acceptance -v
python -m training.tests.check_t03
python -m training.workflow --mode acceptance
```

证据：`training/output/workflow/<run_id>/workflow.json`、各 `check_*.log`；运行产物不入库。

## 6. 交接与下一步

- 本次仅完成 T03；**未提交、未推送**（按 AGENTS.md 需用户授权）。
- 下一任务：**T04（F09 合法 HTML 原文件、F10 未知 schema_version）**，依赖 T02 已满足，可与 T03 独立。
- T04 完成后独立契约应为 12/12；届时再跑完整 acceptance 与 local-demo 并刷新发布状态（T07）。
# T01 修复记录：验收前置与精确服务匹配

**日期** 2026-12-05　**基线 commit** `a2c5202`　**对应问题** F01、F04　**优先级** P1

本记录按 [AGENTS.md](../AGENTS.md) 的交接要求编写：说明修改、复现命令、结果与证据、未修复项和下一步依赖。旧的 [验收报告_2026-12-04.md](../training/验收报告_2026-12-04.md) 未改写。

## 1. 问题与目标

- **F01**：`verify_all._load_pair` 收集了 `NOT_VERIFIED`/`INVALID` 问题，却仍返回非空字典；`run_case` 用 `bool(dict)` 判断，`generated`/`stale` 在 offline 会被写成 `ready`，在线也会继续尝试。
- **F04**：`_norm_url` 把路径与查询整体小写，`_match_service` 精确未命中还按域名回退；同域不同入口会被归到错误服务，报告写 A、实际回放 B。

目标：只有 `verified` + 类型匹配 + 结构校验通过 + 步骤非空的序列才可执行/就绪；服务关联默认只认完整规范化入口，别名必须显式允许。

## 2. 修改内容

| 文件 | 修改 |
| --- | --- |
| `training/verify_all.py` | `_norm_url`：只归一化 scheme/hostname/默认端口/片段，**保留路径与查询大小写**；`_match_service`：默认精确匹配，新增 `allow_domain_alias=False`，域名回退仅在显式开启时使用；`_load_pair`：每张表增加 `executable` 标志（status=verified、类型一致、`seq.problems()` 为空、步骤非空）；`run_case`：就绪判定改为 `upload.executable and download.executable`，在线前置失败返回 `skipped/NO_EXECUTABLE_SEQUENCE` 且不启动浏览器 |
| `training/tests/check_t01.py`（新增） | 正反例回归：verified 双表→ready；generated/stale/空步骤/类型不符→blocked；在线不启动；URL 大小写保留；精确匹配与显式别名 |
| `.gitattributes`（新增） | 见 §4 附带修复 |
| `README.md` | 更新"当前状态"：T01 后独立契约仍有 8 项失败，指向本记录 |
| `docs/issues.json` | F01、F04 标记 `status: fixed`、`fixed_by: T01` |

## 3. 验证

命令均在仓库根目录执行，解释器为 `C:\Users\P\.workbuddy\binaries\python\versions\3.13.12\python.exe`（3.13.14）。

### 3.1 基线复现（未修改的原始克隆，commit `a2c5202`）

```powershell
python -m unittest training.tests.check_acceptance -v
# Ran 12 tests. FAILED (failures=11)
# 通过 2 项；F01 用例的 generated/stale 两个子断言各计一次失败
```

### 3.2 修复后

```powershell
python -m unittest training.tests.check_acceptance -v
# Ran 12 tests. FAILED (failures=8)
# 转绿：test_verifier_rejects_generated_and_stale_sequences（含 generated/stale）
#       test_verifier_does_not_match_different_path_by_domain

python -m training.tests.check_t01
# [结果] 8/8 通过

python -m training.workflow --mode acceptance
# exit 7（预期：契约仍有 8 项失败，未把失败改成跳过或绿）
```

完整验收分项（`training/output/workflow/20261205-002251-d409cadd/workflow.json`）：

| 阶段 | 结果 |
| --- | --- |
| check_browser / planner / executor / downloader / replay / batch / stats | 10 + 20 + 21 + 11 + 12 + 6 + 9 = **89/89，全部通过** |
| contracts | **8 项失败**（由 11 个失败断言降至 8 个测试） |
| workflow-tests | 6/6 通过 |
| 总体 | `status=failed, exit=7, product_release_approved=false` |

仍失败的 8 项（属 T02–T04 范围，本次未动）：

```
test_coverage_counts_unique_urls_not_repeat_attempts      (F05)
test_download_cannot_escape_run_directory                 (F03)
test_log_redaction_removes_url_userinfo                   (F02)
test_matching_html_artifact_is_valid_file                 (F09)
test_no_ready_cases_must_not_return_success               (F07)
test_offline_csv_and_json_use_same_check_denominator      (F06)
test_offline_verification_does_not_mutate_source_database (F08)
test_unknown_schema_version_rejected                      (F10)
```

## 4. 附带修复：fixture 行尾导致 89/89 在默认 Windows 克隆上不可复现

首次完整验收在本机得到 **88/89**：`check_browser` 的"下载事件与落盘"失败。

- 根因：`training/tests/fixtures/sample.txt` 在索引中是 LF，但仓库没有 `.gitattributes`，Git for Windows 默认 `core.autocrlf=true`，检出后变成 CRLF（22 字节），而用例断言的是 LF 字节（`b"step3-sample-payload\n"`）。
- 这不是本次改动引入的问题，但会让任何默认 Windows 克隆复现不出文档中的 89/89。
- 修复：新增 `.gitattributes`，把 `training/tests/fixtures/**` 标为 `-text`（字节原样），并按索引重新检出 fixtures。修复后 `check_browser` 10/10。
- 未削弱任何断言；该用例仍按原始字节比较。

## 5. 风险与未测试

- 只做了本地测试，**没有公网操作**，也未使用任何真实凭据。
- `allow_domain_alias` 目前只是函数参数，未暴露 CLI 开关；如果后续需要"明确别名映射"，应做成配置文件而非默认回退。
- `_norm_url` 会去掉非根路径的尾部斜杠（`/a/` 与 `/a` 视为同一入口）；如果未来出现依赖尾斜杠区分入口的站点，需要重新评估。
- 在线模式在序列不可执行时返回 `skipped/NO_EXECUTABLE_SEQUENCE`；其退出码语义留给 T03（F07）处理，本次未改 `main`。
- 报告中的 `sequence.*.executable` 是新增字段，现有 `render_markdown` 未展示它（不影响 JSON/CSV 读取）。

## 6. 复现与证据位置

```powershell
git -C <repo> log --oneline -1          # a2c5202 基线
python -m unittest training.tests.check_acceptance -v
python -m training.tests.check_t01
python -m training.workflow --mode acceptance
```

证据：`training/output/workflow/<run_id>/workflow.json`、同名目录下各 `check_*.log`；运行产物不入库（由 `training/.gitignore` 忽略）。

## 7. 交接与下一步

- 本次仅完成 T01；**未提交、未推送**（按 AGENTS.md，提交/推送需用户授权）。
- 改动文件：`training/verify_all.py`、`training/tests/check_t01.py`、`.gitattributes`、`README.md`、`docs/issues.json`，以及按索引重新检出的 fixtures（内容无变化，仅行尾）。
- 下一任务建议按计划顺序：**T02（F02 凭据脱敏 + F03 下载目录约束）**，与 T01 无文件冲突（`runlog.py`/`executor.py`/`plan_validator.py`/`models.py`）。
- T03 依赖 T01 已满足；`F07`（无就绪/全跳过不得返回 0）与 `F08`（离线不得改库）仍开放，验收器当前仍会误报。
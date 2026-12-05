# T02 修复记录：凭据脱敏与下载目录约束

**日期** 2026-12-05　**基线 commit** `a2c5202`　**对应问题** F02、F03　**优先级** P1

按 [AGENTS.md](../AGENTS.md) 交接要求编写。T01 的记录见 [FIXES_T01.md](FIXES_T01.md)；旧验收报告未改写。

## 1. 问题与目标

- **F02**：`runlog.mask_url` 直接回填 `parts.netloc`，`https://user:password@host/...` 的用户名和密码会进日志；loader 也允许 userinfo，所以不是不可触达的假设。
- **F03**：`executor._save_dir_for` 接受任意 `save_to` 字符串或其他变量路径（如 `TEST_FILE`、绝对路径、`../`），次序表可以把下载写到本次运行目录之外；函数注释与实现不符。

目标：日志里不出现 URL 凭据（含各种写法与大小写）；下载落盘目录只允许本次 `DOWNLOAD_DIR`，规划、契约、执行三层一致拒绝越界。

## 2. 修改内容

| 文件 | 修改 |
| --- | --- |
| `training/runlog.py` | `mask_url` 用 `hostname + 经验证 port` 重建主机部分，丢弃 userinfo；默认端口归一；`_URL_IN_TEXT` 改为大小写不敏感，`HTTPS://user:pass@...` 同样被处理 |
| `training/executor.py` | `_save_dir_for` 只接受省略或 `DOWNLOAD_DIR`；其余值（绝对路径、`..`、其他变量、子目录）抛 `ActionValidationError`；删除了"其他变量直接返回变量值"与"未知值当路径"两个分支 |
| `training/plan_validator.py` | `_check_params` 对 `save_to` 增加取值校验，规划阶段就拒绝越界 |
| `training/models.py` | `OperationSequence.problems` 增加同一条规则，使手写 JSON、replay 加载、入库前都拦住越界写法（而不只是执行时） |
| `training/data_interface.md` | 更新 `download.save_to` 说明：只允许 `DOWNLOAD_DIR`，三层校验 |
| `training/tests/check_t02.py`（新增） | 正反例：4 种 userinfo 写法、端口保留、普通文本不受影响；合法 `DOWNLOAD_DIR` 可用、6 种越界写法全拒绝、三层校验一致 |
| `docs/issues.json` | F02、F03 标记 `status: fixed`、`fixed_by: T02` |
| `README.md` | 状态行更新为 T01/T02 后仍有 6 项契约失败 |

## 3. 验证

解释器同 T01（Python 3.13.14）。

### 3.1 契约测试（12 项）

```powershell
python -m unittest training.tests.check_acceptance -v
# T01 后：FAILED (failures=8)
# T02 后：FAILED (failures=6)
# 本次转绿：test_log_redaction_removes_url_userinfo
#           test_download_cannot_escape_run_directory
```

### 3.2 T02 正反例

```powershell
python -m training.tests.check_t02
# [结果] 8/8 通过
#  userinfo：audit-user / SYNTHETIC-PASSWORD / 大写 scheme / 百分号编码 / 仅用户名 全部消失
#  目录：省略与 DOWNLOAD_DIR 可用；绝对路径、../、..\、TEST_FILE、DOWNLOAD_DIR/sub、/etc 全部拒绝
```

### 3.3 完整验收

```powershell
python -m training.workflow --mode acceptance
# exit 7（预期：仍有 6 项契约失败，未把失败改成跳过/绿）
```

分项（`training/output/workflow/20261205-113619-0785a705/workflow.json`）：

| 阶段 | 结果 |
| --- | --- |
| browser / planner / executor / downloader / replay / batch / stats | 10+20+21+11+12+6+9 = **89/89 通过**（T01/T02 均未引入回归） |
| contracts | **6 项失败**（由 8 项降至 6 项） |
| workflow-tests | 6/6 通过 |
| 总体 | `status=failed, exit=7`，未宣称通过 |

仍失败的 6 项（属 T03/T04）：

```
test_coverage_counts_unique_urls_not_repeat_attempts      (F05 → T03)
test_no_ready_cases_must_not_return_success               (F07 → T03)
test_offline_csv_and_json_use_same_check_denominator      (F06 → T03)
test_offline_verification_does_not_mutate_source_database (F08 → T03)
test_matching_html_artifact_is_valid_file                 (F09 → T04)
test_unknown_schema_version_rejected                      (F10 → T04)
```

## 4. 行为变化与边界

- `download.save_to` **不再支持子目录**，只允许 `DOWNLOAD_DIR`。这是按"默认公开调用不接受不可信手写 JSON"取的保守口径；确需子目录时应在执行器内部创建，而不是由次序表指定路径。
- `mask_url` 对非默认端口保留 `host:port`，默认端口（80/443）归一后省略；路径与查询一律替换为"路径/参数已脱敏"。
- 未改动 loader 对 userinfo 的接受行为（F02 只要求日志不泄漏）；如果后续要求输入清单拒绝带凭据 URL，应单独立项，避免与导入兼容性混在一起。
- 未处理 F02 之外更宽泛的日志形态（例如 JSON 引号值、`Authorization: Basic`、全角冒号）。这些不在这两个契约用例里，属于后续可另开的加固项，本次不扩大范围，也不谎称已覆盖。

## 5. 复现与证据

```powershell
python -m unittest training.tests.check_acceptance -v
python -m training.tests.check_t02
python -m training.workflow --mode acceptance
```

证据：`training/output/workflow/<run_id>/workflow.json` 与各 `check_*.log`；运行产物不入库。

## 6. 交接与下一步

- 本次仅完成 T02；**未提交、未推送**（按 AGENTS.md 需用户授权）。
- 改动累积在工作区（T01 + T02），`git status` 可见；T01 的 `.gitattributes` 与 fixtures 行尾修复仍在。
- 下一任务：**T03（F05–F08：覆盖率/分母一致/退出码/离线只读）**，依赖 T01 已满足；涉及 `verify_all.py`、`workflow.py`、README、data_interface。
- 之后 T04（F09/F10）依赖 T02，现已解锁。
# T13b 交付记录：R6 批次 2 前的两处可观测性修正

**日期** 2026-12-08　**基线** HEAD `bd13fa4`（T13 已提交，工作区 0 行）　**范围** 导出证据路径、规划稳定性归因、私有文档口径
**未提交** 5 个文件改动 + `docs/FIXES_T13b.md` 新增，全部留在工作区
**不改** 规划/执行逻辑（本批 runner 行为与 T13 完全一致）

## 1. 改动总览

| # | 要求 | 落地 |
| --- | --- | --- |
| 1 | 导出 `evidence` 三级回退 | `scripts/export_eval.py`：`run_summary.evidence_dir` → `plans/<domain>_upload_v1.json`（相对 run 目录）→ 批次目录 → 留空 + JSON `note="evidence_missing=true"`；**永不输出绝对路径** |
| 2 | `after == -1` 不再算不稳定 | `analyzer._verify_selector_stability` 把 `-1` 单列 `probe_error`；`planning_evidence` 输出 `probe_error` 并兼容旧数据（`unstable` 里 `after=-1` 的挪过去）；`check_t13` 补用例 |
| 3 | 出口口径改为「不限定，记录实际 IP/区域」 | 私有包 `01` §3、`05` §6-2 改写；协议 §1/§8 加「换出口必须新开批次，结果不合并」 |
| 4 | 分母 194 → 198、五处文档同步 | `workflow.py` + README / training README / WORKFLOW / AGENT_PLAN / SKILL.md |

## 2. 证据路径三级回退

`plan` 批次没有 `run_summary.json`，`detail` 里也没有 `evidence_dir`，所以 R6 batch1 的 `eval.csv` 的 `evidence` 列 20 行全空（F-28）。现在按下面的顺序取，第一个有值就用：

| 顺序 | 来源 | 输出形式（相对本轮 output 根） |
| --- | --- | --- |
| 1 | `run_summary.results[].evidence_dir` 或 `detail.evidence_dir` | 落在输出根下 → 相对路径；否则按 `runs/...` 截取；已是相对路径则原样 |
| 2 | `<run_dir>/plans/<domain>_upload_v1.json` 存在 | `runs/<batch_id>/plans/<domain>_upload_v1.json` |
| 3 | `<run_dir>/batch.jsonl` 或 `plans/` 存在（说明真跑过这批） | `runs/<batch_id>` |
| 4 | 都没有 | `""`，JSON 每站 `note = "evidence_missing=true"` |

**为什么不给绝对路径**：协议 §3 要求相对本轮 output 根；绝对路径换机器就失效，还会把私有目录名泄进结果。
**为什么批次目录回退要设「真跑过」的门槛**：空目录里拼一个路径出来等于伪造证据。

## 3. `after == -1` 的处理

`locator_count()` 在查询本身失败时返回 `-1`（页面还没就绪、frame 已换），这不是「元素变成 0 个」。R6 batch1 的 `wdfiles.ru`#start_upload_btn` 就是这种情况，报告里差点被读成「不稳定」。

| 数据 | 改前 | 改后 |
| --- | --- | --- |
| `unstable` 条目 | 含 `after=-1` | 只含真的数量变化（0 / 2 / 3…） |
| `probe_error` | 无此字段 | `[{step, selector, before, after: -1, probe_error: true}]` |
| `seq.note` | 会把 `-1` 写成「二次加载不一致」 | 只提示真正不一致的 selector |
| `planning_evidence` | 只输出 `unstable` | 输出 `unstable` + `probe_error`；旧数据/手写 details 里的 `-1` 会自动挪走 |

## 4. 私有包文档 diff（不在仓库，不进 git）

### `01_范围与环境.md` §3

```diff
-| 出口区域 | **中国大陆**（代理出口须为大陆 IP；执行前记录实际出口 IP） | **已拍板（2026-12-07）** |
+| 出口区域 | **不限定**（直连或任意代理节点均可）：**执行前记录实际出口 IP 与区域**（curl api.ipify.org + cloudflare trace），写进当批记录与 exit_ip 字段 | **已拍板（2026-12-08，替代 2026-12-07 的「中国大陆」）**。换出口 → 必须新开批次，结果不合并（协议 §1/§8） |
```

§3 风险条目 2 同步：`确认落在**中国大陆**` → `记录出口 IP 与区域（不限定地区）…同一批内不得换出口`。

### `05_准入与问题.md` §6 第 2 项

```diff
-| 2 | 出口区域与允许跳转域名 | 出口 = **中国大陆**；跳转白名单 = 选中站主域 + 其 CDN/对象存储 | 生效条件：执行前逐站 curl -I 记录最终域名；白名单外跳转即停并记录，不追跳转 |
+| 2 | 出口区域与允许跳转域名 | 出口 **不限定**（2026-12-08 修订，原「中国大陆」作废）；**记录实际出口 IP/区域**；跳转白名单 = 选中站主域 + 其 CDN/对象存储 | 生效条件：每批记录 exit_ip 与区域（api.ipify.org + cloudflare trace 的 loc）；**换出口必须新开批次、结果不合并**；执行前逐站 curl -I 记录最终域名，白名单外跳转即停 |
```

### `10_全量评估协议.md` §1 / §8

```diff
 **工具失败 ≠ 站点不可用。** …
+**换出口必须新开批次，结果不合并。** 出口 IP/区域是最强的环境变量之一：同一批里换过节点，前后两段结果不能合成一个通过率，也不能拿一批的 exit_ip 去解释另一批。做法：换节点就不要用 --resume，直接起一批新的（新的 batch_id），各自的 eval.json 带各自的 exit_ip。
```

§8 新增一行：

```diff
+| 出口 | **不限定地区**；每批记录实际 exit_ip 与区域（api.ipify.org + cloudflare trace 的 loc）。**换出口必须新开批次，结果不合并** |
```

> 上一轮 R6 batch1 已在 §8 把 B4 改成 `bd13fa4`，本轮未再动基线行。

## 5. batch1 重导结果

```bash
python scripts/export_eval.py \
  --checkpoint .../r6/plan_batch01/runs/20261208-145919-821a/batch_checkpoint.json \
  --out-dir      .../r6/plan_batch01/runs/20261208-145919-821a \
  --expect-rows 20 --head bd13fa4 --exit-ip 16.106.82.66
# [完成] 20 行 counts={"L1":18,"L0":1,"ENV":1} evidence_missing=0
```

| 断言 | 结果 |
| --- | --- |
| 行数 = 20 | ✅ 20 |
| `evidence` 非空 | ✅ 20/20 |
| 无绝对路径 / 无盘符 | ✅ 0 条（全部以 `runs/` 开头） |
| `evidence_missing` | ✅ 0 条 |
| 样例 | 计划站 `runs/20261208-145919-821a/plans/hostize.com_upload_v1.json`；无计划站 `runs/20261208-145919-821a` |

断言日志：`E:\desk\爬虫\测试准备\r6\batch1_reexport_check.log`（`rows 20 / evidence_nonempty 20 / absolute_or_drive []`）。

## 6. 测试数字

| 项 | 结果 |
| --- | --- |
| `check_t13` | **12/12**（2.0s）：原 8 项 + evidence 计划回退 / 批次回退 / 缺失标记 / `probe_error` 拆分 |
| `acceptance` | **198/198 + 12/12 + 6/6**，20 阶段全 passed，exit 0、`release=true`、`limitations=[]`，9m24s |
| 证据 | `E:\desk\爬虫\测试准备\t13b\acceptance\20261208-150942-084d3d7f\workflow.json` |
| 分母 | 194 → **198**（T13 8 → 12），五处文档同步 |

四个新用例的实测值：

| 用例 | 实测 |
| --- | --- |
| evidence 回退到计划文件 | `runs/20261208-150000-t13b/plans/planonly.test_upload_v1.json`（相对） |
| evidence 回退到批次目录 | `runs/20261208-150000-t13b`，`note` 为空 |
| 三级都取不到 | `evidence=""`、`note="evidence_missing=true"` |
| `after=-1` | `unstable` 只剩 `#real-gone`（after=0）；`#start_upload_btn` 与 `#other` 进 `probe_error` |

## 7. 改动文件

| 文件 | 改动 |
| --- | --- |
| `scripts/export_eval.py` | `_relative_to()`、`_short_evidence()` 三级回退（返回 `(path, missing)`）、`build_rows(..., run_dir, output_root)`、JSON 每站加 `note`、完成行打印 `evidence_missing=N` |
| `training/analyzer.py` | `_verify_selector_stability` 拆 `unstable` / `probe_error`；`planning_evidence` 输出 `probe_error` 并兼容旧数据 |
| `training/tests/check_t13.py` | 新增 4 项（evidence ×3、probe_error ×1），文档头同步 |
| `training/workflow.py` | `EXPECTED_TOTALS.tests` 194 → **198** |
| `README.md`、`training/README.md`、`training/WORKFLOW.md`、`docs/AGENT_PLAN.md`、`skills/file-share-training/SKILL.md` | 分母与 T13b 摘要同步 |
| `docs/FIXES_T13b.md` | 新增（本文件） |
| 私有包 `01` §3、`05` §6-2、`10_全量评估协议.md` §1/§8 | 出口口径与「换出口不合并」 |

## 8. 未做 / 注意

- **没有改规划/执行逻辑**：`_pick_submit`、`_pick_start_button`、执行循环、浏览器导航一行未动；本轮 diff 只落在导出与证据汇总。
- **`probe_error` 只是标注**：不阻断计划、不重试稳定性校验。真实场景里 `-1` 多来自页面未就绪，重试一次可能还能测成，但那是下一步的事。
- **`evidence_missing=true` 目前只在 JSON 里，CSV 没有对应列**：协议 §3 的 CSV 是固定 10 列，不因为一个边界情况加列；需要筛查时看 `eval.json`。
- **私有包文档不进仓库**：`01`/`05`/协议三处改动只在本机，`git status` 里看不到；仓库侧只有代码与 5 份文档的分母同步。
- 不 commit、不 push。

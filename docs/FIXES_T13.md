# T13 交付记录：R6 前五项整改

**日期** 2026-12-08　**基线** HEAD `8baf2ba`（T11 已提交）　**范围** 评估协议、分享页归因、探测预算、导出脚本
**未提交** 11 个文件改动 + `scripts/export_eval.py`、`training/tests/check_t13.py` 两个新文件，全部留在工作区

本轮的输入是 R6 前的五项整改要求，不是新的站点探索：**没有联网、没有跑公网站点、没有扩站**。

## 1. 五项改动

| # | 要求 | 落地 |
| --- | --- | --- |
| 1 | 协议 §8 B4 改为 `8baf2ba`，每批记录实际 HEAD | §8 的 commit 行改为 `8baf2ba`（并注明 T13 改动在其上）；新增「每批实际 HEAD」一行，落在 `batch_checkpoint.json.head`（批次启动时 `git rev-parse HEAD`），导出写进 `eval.json.head`。**表里的 hash 只是上次核对值，以批次 head 为准** |
| 2 | §2 新增 `L3-F` 并写清区别 | 新增 `L3-F`：上传 + **无 Cookie 独立取回** + 哈希一致（uploadf 归此类）；补「`L2+` / `L3-F` / `L3-T` / `L3-D` 四者区别」对照表；升降级规则改为「只有哈希一致才允许写 `L3-T` / `L3-F`」 |
| 3 | 分享页分类：404/410=dead；429/5xx=env；403=unverified | `_probe_state()` + `_probe_retryable()` 取代原来「4xx/5xx 一律 dead」的判断；`check_t11` 相应改判并补 429、403、410 用例 |
| 4 | 单站探测总预算 ≤120s（含重试），超时记 ENV，run_summary 记 `probe_elapsed` | `PROBE_BUDGET_S = 120.0`：每次尝试前按剩余预算裁剪超时，剩余不足就停止重试并记 `budget_exhausted=True`；探测关掉导航层自带的 3× 重试（两处叠加会失控）；`share_probe_summary()` 输出 `probe_elapsed` / `probe_budget_s` / `budget_exhausted`，`run_summary` 顶层也带 `probe_elapsed` |
| 5 | 新增 `scripts/export_eval.py` + `check_t13` | 由 `batch_checkpoint.json` + `run_summary.json` 汇总出 `eval.csv` / `eval.json`：固定列序、UTF-8 无 BOM、`reason` 枚举校验、行数断言 156（可覆盖）、校验失败不落盘；`check_t13` 8 项本地样例验证 |

## 2. 分享页分类的判据变化

| HTTP | 改前（T11） | 改后（T13） | 理由 |
| --- | --- | --- | --- |
| 404 / 410 | `dead` | `dead`（不重试） | 链接确实没了 |
| 400 / 405 / 406 / 451 | `dead` | `dead` | 请求本身不对，重试无意义 |
| **500 / 502 / 503** | **`dead`** | **`env_anomaly`**（重试 1 次，`env_flaky=true`） | 对端临时故障，判死等于把机房抖动算成站点不可用 |
| **429** | **`dead`** | **`env_anomaly`**（重试 1 次） | 限流是临时的 |
| **403** | **`dead`** | **`unverified`**（不重试） | CDN 按 UA/地区挡很常见；页面证据可能仍指向真实文件，交给 `SHARE_LINK_NOT_VERIFIED` / blocked 判定 |
| 401 / 402 | `dead` | `unverified` | 鉴权/付费，不是死链 |
| 0 / 超时 / 连接错误 | `env_anomaly` | `env_anomaly` | 不变 |

错误码映射随之调整：`env_anomaly` → `ENV_FLAKY`（不判站点死）；`dead` → `SHARE_LINK_DEAD`；`unverified` → `SHARE_LINK_NOT_VERIFIED`。

## 3. 探测预算怎么算

```
预算 120s（含重试）
├─ 第 1 次：timeout = min(20s × 1, 剩余)
├─ 能重试的状态（0 / 408 / 425 / 429 / 5xx / 连接错误）
│   └─ 第 2 次：timeout = min(20s × 2, 剩余)
└─ 剩余 ≤ 0.5s → 停止重试，budget_exhausted=True
```

关键一点：`_probe_share_once` 里调 `manager.open(..., allow_nav_retry=False)`。**导航层自带一次 3× 超时重试**，和探测层的 2 次叠起来最坏是 2×2 次导航，120s 就兜不住了。关掉内层后，单站探测耗时上界≈预算 + 一次尝试的收尾时间，实测 1.08s（1.2s 预算的用例）。

## 4. 导出的口径

`scripts/export_eval.py` **只搬运、不判站点**：批次 item 里写了 `detail.level` 就原样用，没写才按协议 §3 推。

| 输入特征 | 推导 level |
| --- | --- |
| `storage_policy=p2p_sender_online` | `P2P` |
| `AUTH_REQUIRED` / `CAPTCHA_REQUIRED` / `PAYMENT_REQUIRED` / status=blocked | `BLOCKED` |
| `ENV_FLAKY` / `NETWORK_ERROR` / `SHARE_LINK_UNREACHABLE` 或 `share_probe.env_flaky` | `ENV` |
| 哈希一致（工具下载；replay 批次） | `L3-T`（replay 记 `L3-D`） |
| 分享页校验通过（`share_verified` / `link_state=ok`） | `L2+` |
| 上传完成但链接未通过/失效 | `L2` |
| 定位器/规划/取链/超时类失败 | `TOOL` |
| 未识别上传入口 | `L0` |
| 只有计划、未上传 | `L1` |

**一个实测踩到的坑**：计划批次里「没有上传入口」的站点在 `batch_items` 里也记成 `status=blocked`（R3 的第 21–40 行批次有 4 个）。如果按 `status=blocked` 直接映射成 `BLOCKED`，这 4 个会被误报成「站点要求身份/人机/付费」。所以判序改成：先看错误码（`NO_UPLOAD_ENTRY` → `L0`），只有**没有错误码**的 blocked 才落 `BLOCKED`。拿 R3 的真实批次回放一遍，结果是 `13×L1 + 4×L0 + 3×ENV`，与当时记录的「13 planned / 4 no_upload_entry / 3 网络失败」完全对得上（`t13/sample_real/eval.csv`）。

`L3-F` 不自动推导——它要人工取回证据，所以必须在 `detail` 里显式写 `"level": "L3-F"` 并附 `detail.direct_fetch`（链接、命令、字节数、sha256、日期）。这是**故意的**：导出器不该替人猜「有没有真的取回字节」。

退出码：`0` 成功、`2` 枚举/输入校验失败、`3` 行数断言失败、`4` 参数或读取失败。校验失败时**不写文件**，避免半成品被当成结果。

## 5. 复现命令

```bash
cd E:/desk/爬虫/skill
PY=C:/Users/P/.workbuddy/binaries/python/versions/3.13.12/python.exe

# 3) 分享页分类（含 429/403/410/预算）
"$PY" -m training.tests.check_t11        # 14/14

# 5) 导出脚本
"$PY" -m training.tests.check_t13        # 8/8

# 全量门禁
"$PY" -m training.workflow --mode acceptance --output-dir <隔离目录>
```

导出的实际用法（真实批次）：

```bash
"$PY" scripts/export_eval.py \
  --checkpoint <私有目录>/runs/<batch>/batch_checkpoint.json \
  --run-summary  <私有目录>/runs/<run>/run_summary.json \
  --out-dir      <私有目录>/runs/<batch>/ \
  --expect-rows  156 --baseline B4 --exit-ip <本批出口 IP>
```

## 6. 测试数字

| 套件 | 结果 | 说明 |
| --- | --- | --- |
| `check_t11` | **14/14**（82.2s） | 原 9 项 + 410 / 429 / 403 / 预算 / `share_probe` 字段；500 改判 `env_anomaly` |
| `check_t13` | **8/8**（1.4s） | 基本导出、level 矩阵（10 种）、replay→L3-D、未知 reason exit 2、行数 exit 3、重复 row exit 2、`--lenient`、`--head` |
| `acceptance` | **194/194 + 12/12 + 6/6**，20 阶段全 passed，exit 0、`release=true`、`limitations=[]`，9m21s | `E:\desk\爬虫\测试准备\t13c\acceptance\20261208-114808-afb4180a\workflow.json` |
| 分母 | 181 → **194**（T11 +5、T13 +8） | 五处文档同步：README、training/README、WORKFLOW、AGENT_PLAN、SKILL.md |

`check_t11` 新增/改判的实测值：

| 用例 | 实测 |
| --- | --- |
| 404 | `dead`，`attempts=1`，不重试 |
| 410 | `dead`（已删除/过期） |
| 500 | `attempts=2`、`env_flaky=true`、`env_anomaly`（**不再 dead**） |
| 429 | `attempts=2`、`env_anomaly` |
| 403 | `unverified`、`attempts=1`、`env_flaky=false` |
| 预算 1.2s + 无响应 | 只试 1 次即停、`budget_exhausted=true`、`probe_elapsed=1.08s` |
| `share_probe` 字段 | 200 正常页 → `probe_elapsed>0`、`probe_budget_s=60`、`checked_at` 有值 |

## 7. 改动的文件

| 文件 | 改动 |
| --- | --- |
| `training/executor.py` | 新增 `PROBE_BUDGET_S`、`_PROBE_DEAD_STATUS` / `_PROBE_ENV_STATUS` / `_PROBE_UNVERIFIED_STATUS`、`_probe_retryable()`、`_probe_state()`、`share_probe_summary()`；`verify_share_link` 改为「预算内最多 2 次尝试 + 三分法归因」，返回 `attempts` / `env_flaky` / `link_state` / `probe_elapsed` / `probe_budget_s` / `budget_exhausted`；`_probe_share_once` 关掉内层导航重试；`train_upload` 的 ENV 分支带上预算与耗时信息 |
| `training/browser.py` | `_nav_with_retry(..., allow_retry=True)`，`SessionManager.open(..., allow_nav_retry=True)`——默认行为不变，只有分享页探测关掉 |
| `training/batch.py` | `_git_head()` + 检查点 `head` 字段（取不到返回空串，不阻断批次） |
| `scripts/export_eval.py` | **新增**：CSV/JSON 导出、level 推导、reason 枚举、行数断言、`--lenient` / `--head` / `--exit-ip` |
| `training/tests/check_t11.py` | 500 改判；新增 410 / 429 / 403 / 预算 / `share_probe` 五项 |
| `training/tests/check_t13.py` | **新增** 8 项 |
| `training/workflow.py` | `SUITES` 加 `t13`；`EXPECTED_TOTALS.tests` 181 → **194** |
| `README.md`、`training/README.md`、`training/WORKFLOW.md`、`docs/AGENT_PLAN.md`、`skills/file-share-training/SKILL.md` | 组数 17 → 18、分母 → 194、补 T13 摘要 |
| `docs/issues.json` | 新增 F25（分类过粗）、F26（无探测预算）、F27（不记 HEAD），均 fixed |
| `10_全量评估协议.md`（私有目录） | §2 加 `L3-F` 与四者对照；§7 补导出脚本与退出码；§8 改 `8baf2ba` + 每批 HEAD + 探测预算 |

## 8. 未做 / 未测

- **没有跑真实站点**：本轮不联网，`env_anomaly` / `unverified` 的新判据只在本地 fixture 上验过，真实 429/403 样本要等 R6。
- **导出脚本没在真实 156 行批次上跑过**：只用了 2–10 行的本地样例；真实批次的 `source_row` 是否连续、`run_summary` 是否会漏站，要等 R6 第一批验证（行数断言就是为这个准备的）。
- **`L3-F` 依赖人工填写**：uploadf 这类结果需要在批次 item 里显式写 level，否则导出会落到 `L2+`。
- **`ENV_FLAKY` 与 `SHARE_LINK_DEAD` 的报表口径**：下游若按 failed 统计站点失败率，需显式排除 `ENV_FLAKY`（协议 §2 已写，代码未强制）。

## 9. 我没有改哪些测试

- `check_acceptance.py`（12 项独立契约）：**一个字没动**；
- `check_browser` / `check_planner` / `check_executor` / `check_downloader` / `check_replay` / `check_batch` / `check_stats`：**没动**；
- `check_t04`–`check_t10`、`check_t08`、`check_t09`：**没动**；
- 没有任何 `skip` / `expectedFailure` / 放宽断言；`check_t11` 只改了 500 的期望（旧期望是本次要修的错误判据），另加 5 项。

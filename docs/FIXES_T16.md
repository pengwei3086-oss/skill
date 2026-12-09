# T16：猜测不算 TOOL、邮件渠道不当提交、覆盖表两套计数

**日期** 2026-12-09　**基线** `01cfbcc`（T15 已提交）　**改动** 9 改 2 新，全部留在工作区

## 1. 问题（R6 批 5 只读扫描发现）

| 编号 | 站点 | 现象 | 后果 |
| --- | --- | --- | --- |
| F-R6-10 | `nosus.foo`、`pond.sh`、`putroom.com` | 只有 `CLOSED_SHADOW_ROOT_POSSIBLE` 却判 `TOOL_DOM_UNREADABLE` | 框架元素（`next-route-announcer` / `astro-island`）把 L0 抬成 TOOL，TOOL 口径污染 |
| F-R6-11 | `purpurritransfer.com` | 提交选中「**Invia via email**」 | 点的是邮件渠道，不生成分享链接 |
| — | 汇总 | 明细 100 行被当成 100 个站点 | 复测的 seq 20 被数两次，ENV 口径 5 vs 4 |

### 为什么会误判（不是简单加个词）

`browser.py` 的判定是「**没有 file input + 页面有自定义元素** → `CLOSED_SHADOW_ROOT_POSSIBLE`」，
连 warning 文案都是「**若其**使用 closed shadow root」。也就是说它天生是**猜测**，不是观测到的失败。
T15 把这个猜测直接映射成 `TOOL`，等于把“看不见”当成“读失败”。

## 2. 修复

### 2.1 猜测 ≠ 证据

| 类型 | 标记 | 结论 |
| --- | --- | --- |
| 真实 frame 失败 | `FRAME_EVALUATE_FAILED`、`FILE_INPUT_NOT_COLLECTED`，或「无法读取」**且文本里有 frame 语境** | `TOOL_FRAME_ERROR` → `TOOL` |
| 真实 DOM 失败 | 跨域 `SecurityError`、`SHADOW_READ_FAILED`、`跨域读取失败` | `TOOL_DOM_UNREADABLE` → `TOOL` |
| 猜测 | `CLOSED_SHADOW_ROOT_POSSIBLE`、`closed shadow root`、`SHADOW_ROOT` | `NO_UPLOAD_ENTRY` → **`L0`**，`details.shadow_possible=true` |

框架代码第一次改的时候踩过一次：`_FRAME_MARKERS` 里留了裸的「无法读取」，而 T15 的笼统错误文案
「工具无法**读取**页面局部 DOM…」也含这四个字 → 猜测又被判成 frame 失败（`check_t16` 直接复现）。
现在 frame 判定要求**同时有 frame 语境**：

```python
def _is_frame_marker(text: str) -> bool:
    if "FRAME_EVALUATE_FAILED" in text or "FILE_INPUT_NOT_COLLECTED" in text:
        return True
    return "无法读取" in text and "frame" in text.lower()
```

落盘位置：

- `analyzer.plan_upload`：`details["shadow_possible"]=True` + `details["shadow_hints"]`，`skip_reason` 保持 `NO_UPLOAD_ENTRY`；
- `planning_evidence()` 增 `shadow_possible` 与 `email_channels` 两个字段，批次 detail 能直接看到；
- `export_eval`：`_shadow_possible()` 读 `detail` / `detail.planning` / 文本；JSON 每站 `note` 里写 `shadow_possible=true`；
  旧批次（T15 时写成 `TOOL_DOM_UNREADABLE` 的）导出时按「无真实证据」**降回** `NO_UPLOAD_ENTRY` + `L0`。

### 2.2 邮件渠道不当提交

```python
_EMAIL_RE = re.compile(r"\b(?:e-?mail|mail|courriel)\b")
_EMAIL_CJK = ("邮件", "邮箱", "電子郵件", "电子邮件")
```

用词边界的原因是 `mailbox` / `mailfile` 这类 id 不该被误伤。两个 picker 都排除；
没有提交时，把可见的 button/link 渠道写进 `details["email_channels"]`，并写进计划 `note`：
「仅识别到邮件发送渠道（…），未点击；按选择即上传处理」。**不硬造提交**。

### 2.3 覆盖表两套计数

`check_coverage.py` 新增：

```
[计数] batch_rows=100 level={'ENV': 5, 'L0': 20, 'L1': 74, 'TOOL': 1}
[计数] unique_seq=99 level={'ENV': 4, 'L0': 20, 'L1': 74, 'TOOL': 1}（跨批汇总用这一套）
```

复测取**最近一批**的 level；两批 level 不一致时会额外打印 `[计数] 复测站 level 不一致`。

## 3. 重导批 4 / 批 5

用同一份 checkpoint 重导，再用 **HEAD 版导出器**（`git show HEAD:scripts/export_eval.py`）
对同一 checkpoint 各导一份，逐行比对 `row` 与 `evidence`：

| 批次 | row 全同 | evidence 全同 | 重导前 counts | 重导后 counts |
| --- | --- | --- | --- | --- |
| 批 4 | ✅ | ✅（diff=0） | `L1 16 / L0 3 / TOOL 1` | **`L1 16 / L0 4`** |
| 批 5 | ✅ | ✅（diff=0） | `L1 13 / L0 4 / TOOL 3` | **`L1 13 / L0 7`** |

改判的 4 个站：批 4 `fromsmash.com`（seq 67）、批 5 `nosus.foo`（84）、`pond.sh`（91）、`putroom.com`（93）。

## 4. 覆盖与 TOOL 总量

```
[完成] 100 行 / 5 批 → r6/coverage.csv
[覆盖] 序号 1..99；缺号 0 个 []
[计数] batch_rows=100 level={'ENV': 5, 'L0': 20, 'L1': 74, 'TOOL': 1}
[计数] unique_seq=99 level={'ENV': 4, 'L0': 20, 'L1': 74, 'TOOL': 1}（跨批汇总用这一套）
[重复] seq 20（复测）：batch_…_f9ad、batch_…_1526 → ['https://freefilesshares.com']
[下一步] 下一批从 seq 100 起
```

**1..99 的 TOOL 只剩 1 个**：`filemissile.com`（seq 53 / 批 3-HK）的 `TOOL_FRAME_ERROR`——
真实 frame 读不到，符合 §2 的“正向证据”。`ENV` 唯一口径是 **4**（明细 5 行里多一个 seq 20 复测）。

## 5. purpurritransfer 重规划（只读，0 上传）

出口 `16.162.212.72` / `loc=HK`（与批 4/5 同地区）。

| 项 | 批 5 计划 | 重规划后 |
| --- | --- | --- |
| 提交 | `click`「Invia via email」 | **无 click**（`submit_strategy=none`、`submit_missing=NO_SUBMIT_CONTROL`） |
| 步骤 | 5 步（含点邮件） | **4 步**：navigate → upload_file `#fileInput` → wait → extract_link |
| 计划 note | — | 「仅识别到邮件发送渠道（Invia via email），未点击；按选择即上传处理」 |

页面静态复核（只读 GET，200 / 252KB）：`input[type=file]` ×2，`share` 6 次（多为 meta/JS），
`condividi` 0 次；可见按钮只有语言切换、搜索、菜单（都在 chrome 区）。
**没有独立的“分享/生成链接”按钮**，所以按「选择即上传」处理，`L1` + note，不造提交步骤。
证据：`r6/replan_t16_purpur/runs/20261209-154704-5f4c/plans/purpurritransfer.com_upload_v1.json`。

## 6. 测试（新增 `training/tests/check_t16.py`，6 项）

1. 只有 `CLOSED_SHADOW_ROOT_POSSIBLE` → `NO_UPLOAD_ENTRY` + `details.shadow_possible`（+ `planning_evidence`）；
2. 真实读取失败仍 TOOL：`SHADOW_READ_FAILED/SecurityError` → `TOOL_DOM_UNREADABLE`，frame → `TOOL_FRAME_ERROR`；
3. 「Invia via email」→ 0 click、`submit_strategy=none`、`email_channels` 非空、计划 note 写明；
4. 真 submit（`#go`「Upload」）仍恰好一步 click；
5. 导出：老数据 `TOOL_DOM_UNREADABLE` 但只有猜测 → `L0` + note `shadow_possible=true`；
   `SecurityError` → `TOOL`；frame 文案 → `TOOL_FRAME_ERROR`；纯净 `NO_UPLOAD_ENTRY` → `L0`（counts `L0 2 / TOOL 2`）；
6. 覆盖表两套计数：`batch_rows=5`、`unique_seq=4`，level 分布分别输出。

**T15 的两条断言按新口径改了**（这是 T16 的行为变更，不是放宽测试）：

| 位置 | 改前 | 改后 |
| --- | --- | --- |
| `check_t15` 第 5 项 | `CLOSED_SHADOW_ROOT_POSSIBLE` → `TOOL_DOM_UNREADABLE` | 猜测 → `NO_UPLOAD_ENTRY` + `shadow_possible`；`SHADOW_READ_FAILED` → `TOOL_DOM_UNREADABLE` |
| `check_t15` 第 6 项 | 旧 shadow 文案 → `TOOL`（counts `TOOL 3 / L0 1`） | 旧 shadow 文案 → `L0` + note；真实失败 → `TOOL`（counts `TOOL 2 / L0 2`） |

其余 T15 用例（←Back、词边界、upload_trigger、真 submit）未动。

分母 212/218 → **224**（22 组），同步 `workflow.py`、`README.md`、`training/README.md`、
`training/WORKFLOW.md`、`docs/AGENT_PLAN.md`、`skills/file-share-training/SKILL.md`。

## 7. 门禁

（结果见 §7.1）

### 7.1 结果

```bash
python -m training.workflow --mode acceptance --output-dir <私有>/t16/acceptance
```

| 项 | 结果 |
| --- | --- |
| 自测 | **224/224**（`tests.actual = expected = 224`） |
| 独立契约 | **12/12** |
| 工作流自测 | **6/6** |
| 阶段 | **24 个全 passed**（22 组自测 + contracts + workflow-tests） |
| 退出码 / 发布 | `0` / `release=true`、`limitations=[]` |
| 耗时 | 9m48s |
| 证据 | `E:\desk\爬虫\测试准备\t16\acceptance\20261209-154826-c973f242\workflow.json` |

分组计数：`check_t16` 6/6、`check_t15` 6/6、`check_t14` 6/6、`check_t13` 13/13、`check_t13c` 6/6（其余未变）。

## 8. 文件清单（工作区，未提交）

| 文件 | 性质 | 内容 |
| --- | --- | --- |
| `training/analyzer.py` | 改 | 标记拆成「真实失败 / 猜测」；`_is_frame_marker` 要 frame 语境；`_scan_snapshot`；`_is_email_channel` 两个 picker 接入；`email_channels` / `shadow_possible` 写 details 与计划 note；`planning_evidence` 增两字段 |
| `training/train.py` | — | 未改（`TOOL_DOM_UNREADABLE` 分支沿用 T15） |
| `scripts/export_eval.py` | 改 | 标记拆分 + frame 语境；旧 `TOOL_DOM_UNREADABLE` 无证据时降回 `NO_UPLOAD_ENTRY`；JSON note 加 `shadow_possible=true`；文档表同步 |
| `scripts/check_coverage.py` | 改 | `_level_counts` / `unique_rows` + 两套计数输出；docstring |
| `training/tests/check_t16.py` | **新** | 6 项 |
| `training/tests/check_t15.py` | 改 | 两条断言按 T16 口径改（见 §6） |
| `training/workflow.py` | 改 | `SUITES` 加 `t16`；分母 218 → 224 |
| `README.md` / `training/README.md` / `training/WORKFLOW.md` / `docs/AGENT_PLAN.md` / `skills/file-share-training/SKILL.md` | 改 | 分母与套件数同步（224 / 22 组） |
| `docs/FIXES_T16.md` | **新** | 本文 |

私有包：`r6/R6_batch04.md` / `R6_batch05.md` 补记、`r6/00_egress_t16_replan.log`、`r6/replan_t16_purpur/`、
`r6/coverage.csv`（两套计数）。协议 §2（TOOL 要正向证据）、§3（reason 定义）、§7（两套计数口径）已同步。

已安装 skill `~/.codex/skills/file-share-training` 需重新同步（SKILL.md 有改动）。

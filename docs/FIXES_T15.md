# T15：返回按钮不当提交 + 读不到 DOM 统一记 TOOL

**日期** 2026-12-09　**基线** `dbdbdef`（T14 已提交）　**改动** 10 改 2 新，全部留在工作区

## 1. 问题（R6 批 4 只读扫描发现，当时未改代码）

| 编号 | 站点 | 现象 | 后果 |
| --- | --- | --- | --- |
| F-R6-09 | `filetransferx.com` | 提交控件选中 `#send-pick-back`「**← Back**」，计划第 4 步写成「提交上传」 | 真上传时点返回，必然退回选文件之前 |
| F-R6-08 | `fromsmash.com` | `CLOSED_SHADOW_ROOT_POSSIBLE`（自定义元素的 closed shadow root 不可见）却记 `NO_UPLOAD_ENTRY` / `L0` | 把**工具读不到**算成**站点没有入口**，L0 虚高 |

两个都不是文案关键词缺失那么简单：

- `#send-pick-back` 的 `id` 里带 `send`，`_roles_for` 按 `_blob`（含 id）给了 `submit` 角色；
  T14 的菜单词（menu/more/actions/mode…）不含 back，`_CONSENT_WORDS` 有 `cancel/close`
  但没有 `back/return/previous`，于是整条链路放行。
- T14 只认 `FRAME_EVALUATE_FAILED` / 「无法读取」，shadow root 与跨域是同一个问题的
  另一种写法，没被识别。

## 2. 修复

### 2.1 返回/上一步：词边界，不用子串

```python
_BACK_RE = re.compile(r"\b(?:back|return|previous|prev)\b")
_BACK_CJK = ("返回", "上一步", "后退", "回退", "返 回")
_ARROW_CHARS = ("←", "→", "⟵", "⟶", "◀", "▶", "‹", "›")
```

- 比对范围与同意类一致：`label / text / aria-label / id / name`（`#send-pick-back` 的
  文案只有「← Back」，能证明语义的是 id）；
- **必须用 `\b`**：`previous` 含 `prev`，`preview` 也含 `prev`，子串匹配会把
  「Preview files」误判成返回。测试专门钉了这条。
- 箭头本身就是导航语义，`←` / `→` 直接命中。

接入点：`_pick_submit` 与 `_pick_start_button` 都加 `_is_back_like()` 排除。

### 2.2 `upload_trigger` 不能单独当提交

```python
roles = set(candidate.roles)
if "submit" not in roles:                       # 只有 upload_trigger
    if control.control_type != "button" or _is_navigation_like(candidate):
        continue
```

`upload_trigger` 只表示「文案里出现 upload」，`<a role=button href="/upload">Upload</a>`
也会拿到它（`sbClassify` 对 `role=button` 返回 `button`），点了是跳转不是提交。
所以要求：真 button 语义（`tag` 已限 `button`/`input`，排除 `div`/`a` 伪装）+ 不带会
跳转的 `href`（`javascript:` / `#` / `mailto:` / `tel:` 不算导航）。

`_pick_start_button` 同样排除带真实 href 的控件。

### 2.3 读不到 DOM：`TOOL_DOM_UNREADABLE`

| 层 | 改动 |
| --- | --- |
| `analyzer._unreadable_hits` | 同时看快照的 `unsupported` **和** `warnings`；frame 标记（`FRAME_EVALUATE_FAILED`/「无法读取」）与 DOM 标记（`CLOSED_SHADOW_ROOT_POSSIBLE`/`SHADOW_ROOT`/`shadow root`/`cross-origin`/跨域）都算 |
| `plan_upload` | 没有规则步骤时：有 frame 标记 → `TOOL_FRAME_ERROR`；否则有 DOM 标记 → `TOOL_DOM_UNREADABLE`；都没有才是 `NO_UPLOAD_ENTRY`。细节写 `details.unreadable`（frame 子集另写 `frame_errors`，保持 T14 字段不变） |
| `train.py` | 单站与批量两条路径都加 `TOOL_DOM_UNREADABLE` 分支：`status=failed` + `error_code` + 可读 error |
| `models.ERROR_CODES` | 加 `TOOL_DOM_UNREADABLE` |
| `export_eval.py` | `REASONS` / `TOOL_CODES` 加码；`_unreadable_kind()` 按文案回溯（兼容旧 checkpoint）；`NO_UPLOAD_ENTRY` 仅在没有读不到证据时才落 `L0` |

老数据不需要重跑：`_unreadable_kind()` 读 `item.error` / `detail.note` / `detail.unreadable` /
`detail.frame_errors` / `result.error`，批 4 的 `fromsmash.com` 就是靠 error 文案改判的。

## 3. 批 4 重导

```bash
python scripts/export_eval.py \
  --checkpoint .../r6/plan_batch04/runs/20261209-132211-df4d/batch_checkpoint.json \
  --out-dir    .../r6/plan_batch04/runs/20261209-132211-df4d \
  --expect-rows 20 --head dbdbdef --exit-ip 16.106.6.38
```

| 项 | 重导前 | 重导后 |
| --- | --- | --- |
| level | `L1 16 / L0 4` | **`L1 16 / L0 3 / TOOL 1`** |
| reason | `PLANNED 16 / NO_UPLOAD_ENTRY 4` | `PLANNED 16 / NO_UPLOAD_ENTRY 3 / TOOL_DOM_UNREADABLE 1` |
| `row` | 60..79 | 60..79（不变） |
| `evidence` | 20/20 相对路径 | 20/20（不变） |
| `head` / `exit_ip` | `dbdbdef` / `16.106.6.38` | 不变 |

唯一改判：`fromsmash.com`（seq 67 / row 68）`L0` → `TOOL`。四批覆盖复跑仍是
**80 行 / 序号 1..79 连续 / seq 20 单列复测 / 下一批 80**——改的是 level，不是行号。

## 4. 真实站点重规划（只读）

`filetransferx.com` 用同一套参数重规划（plan 模式，0 上传），出口 `16.162.212.72`
（`loc=HK`，与批 1/2/3-HK/4 同地区、IP 变了，按协议 §1 可汇总但要分列出口）：

| 项 | 修前（批 4 计划） | 修后 |
| --- | --- | --- |
| 提交控件 | `#send-pick-back`「← Back」 | **`#btn-go-send`「SEND FILES」** |
| `submit_strategy` | `submit` | `submit` |
| 步骤 4 | `click` ← Back，note「提交上传」 | `click` SEND FILES，note「提交上传」 |

也就是说：返回按钮不再被选中，站点真正的发送按钮被选了出来。证据
`r6/replan_t15_filetransferx/runs/20261209-133615-753f/plans/filetransferx.com_upload_v1.json`。

## 5. 测试（新增 `training/tests/check_t15.py`，6 项）

1. filetransferx 形态（`#send-pick-back`「← Back」）→ 0 click，`submit_missing=NO_SUBMIT_CONTROL`；
2. 词边界：`Previous` / `Return to start` / `← Back` 判返回，`Preview files` 不误伤，`Upload` 不误判；
3. 真 submit（`#go`「Upload」在 form 内）仍恰好一步 click；
4. `upload_trigger` 需 button 语义且非导航：`<a role=button href=/upload>` 0 click，`<button>Upload</button>` 仍选中；
5. 快照有 `CLOSED_SHADOW_ROOT_POSSIBLE` → `skip_reason=TOOL_DOM_UNREADABLE`；**反例**：只有「检测到 N 个开放 shadow root，已尝试穿透采集」的 warning → 仍是 `NO_UPLOAD_ENTRY`；
6. 导出三态：`TOOL_DOM_UNREADABLE` 新数据 → TOOL；`NO_UPLOAD_ENTRY` + shadow 文案老数据 → TOOL/`TOOL_DOM_UNREADABLE`；
   frame 老数据仍是 `TOOL_FRAME_ERROR`；纯净 `NO_UPLOAD_ENTRY` 仍是 `L0`（counts `TOOL 3 / L0 1`）。

分母 212 → **218**，同步 `workflow.py`、`README.md`、`training/README.md`、
`training/WORKFLOW.md`、`docs/AGENT_PLAN.md`、`skills/file-share-training/SKILL.md`。

## 6. 门禁

```bash
python -m training.workflow --mode acceptance --output-dir <私有>/t15/acceptance
```

（结果见 §7）

## 7. 门禁结果

| 项 | 结果 |
| --- | --- |
| 自测 | **218/218**（`tests.actual = expected = 218`） |
| 独立契约 | **12/12** |
| 工作流自测 | **6/6** |
| 阶段 | **23 个全 passed**（21 组自测 + contracts + workflow-tests） |
| 退出码 / 发布 | `0` / `release=true`、`limitations=[]` |
| 耗时 | 9m49s |
| 证据 | `E:\desk\爬虫\测试准备\t15\acceptance_r2\20261209-134736-e3fc3055\workflow.json` |

分组计数：`check_t15` 6/6、`check_t14` 6/6、`check_t13` 13/13、`check_t13c` 6/6、
`check_t10` 7/7、`check_browser` 10/10、`check_planner` 20/20（其余未变）。

## 8. 文件清单（工作区，未提交）

| 文件 | 性质 | 内容 |
| --- | --- | --- |
| `training/analyzer.py` | 改 | `_BACK_RE`/`_BACK_CJK`/`_ARROW_CHARS`、`_is_back_like`、`_is_navigation_like`、`_FRAME_MARKERS`/`_DOM_MARKERS`/`_is_frame_marker`/`_unreadable_hits`；两个 picker 接入；`plan_upload` 分流 `TOOL_DOM_UNREADABLE` |
| `training/train.py` | 改 | 单站 + 批量两条路径加 `TOOL_DOM_UNREADABLE` 分支 |
| `training/models.py` | 改 | `ERROR_CODES` 加 `TOOL_DOM_UNREADABLE` |
| `scripts/export_eval.py` | 改 | `REASONS`/`TOOL_CODES` 加码；`_unreadable_kind`/`_has_dom_unreadable`；`_frame_error_text` 收 `detail.unreadable`；删掉被替代的 `_has_frame_error` |
| `training/tests/check_t15.py` | **新** | 6 项 |
| `training/workflow.py` | 改 | `SUITES` 加 `t15`；分母 212 → 218 |
| `README.md` / `training/README.md` / `training/WORKFLOW.md` / `docs/AGENT_PLAN.md` / `skills/file-share-training/SKILL.md` | 改 | 分母与套件数同步（218 / 21 组） |
| `docs/FIXES_T15.md` | **新** | 本文 |

私有包：`r6/R6_batch04.md` 补记（T15 重导 + 重规划）、`r6/00_egress_t15_replan.log`、
`r6/replan_t15_filetransferx/`；协议 §3 的 `reason` 枚举补 `TOOL_DOM_UNREADABLE`。

已安装 skill `~/.codex/skills/file-share-training` 需重新同步（SKILL.md 有改动）。

## 9. 一处自查修正（第二次门禁的原因）

第一版 `_DOM_MARKERS` 里放了裸的 `"shadow root"`。`browser.py` 对**开放** shadow root 会写
`检测到 N 个开放 shadow root，已尝试穿透采集`——开放的是**能读**的（已经穿透采集），
按裸串匹配会把这类页面误判成「读不到」，把真的没入口的站点从 `L0` 升级成 `TOOL`。

改成只认 `CLOSED_SHADOW_ROOT_POSSIBLE` / `SHADOW_ROOT` / `closed shadow root` /
`CROSS_ORIGIN` / `cross-origin` / 跨域，并在 check_t15 第 5 项补了开放 shadow root 的反例。
改完重跑批 4 导出仍是 `L1 16 / L0 3 / TOOL 1`，门禁重跑 **218/218 + 12/12 + 6/6**。

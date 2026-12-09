# T14：菜单/模式开关不当提交、frame 读不到记 TOOL（批 4 前）

**日期** 2026-12-09　**基线** `62e3032`（T13c 已提交）　**改动** 5 改 2 新，全部留在工作区
**触发** R6 批 3 只读扫描的两处误判：①`file.kiwi` 的 `#upload-more-trigger`「More upload actions」、`fileshot.io` 的 `#modeUpload`「Encrypted Upload」被选成提交控件；②`everytransfer.com` 的嵌套 iframe 读不到，却被记成 `NO_UPLOAD_ENTRY` / `L0`——工具受限算成了站点没有入口。

---

## 1. 改了什么

| # | 问题 | 处置 | 文件 |
| --- | --- | --- | --- |
| 1 | 菜单/模式开关被当提交 | `sbDescribe` 新采 `role` / `aria-haspopup` / `aria-expanded` / `aria-pressed`；新增 `_is_menu_like()`：角色属 menu/menuitem/menubar/switch/tab/combobox、或带上述属性、或文案/id 命中 `_MENU_WORDS` → 两个 picker 都不选 | `training/browser.py`、`training/analyzer.py` |
| 2 | frame 读不到 → 误判"站点没入口" | plan 阶段收 `FRAME_EVALUATE_FAILED`/「无法读取」→ `skip_reason=TOOL_FRAME_ERROR`、`details.frame_errors`；`train.py` 记 `status=failed` + `error_code=TOOL_FRAME_ERROR`；导出映射 `TOOL`，只有**纯净** `NO_UPLOAD_ENTRY` 才落 `L0`（老数据靠 error 文案回溯） | `training/analyzer.py`、`training/train.py`、`training/models.py`、`scripts/export_eval.py` |
| 3 | 没有回归 | 新增 `check_t14` 6 项 | `training/tests/check_t14.py`（新） |

分母：`206 → 212`。同步 `workflow.py`、README、training/README、WORKFLOW、AGENT_PLAN、SKILL.md 六处。

---

## 2. 菜单/开关：为什么文案过滤不够

`file.kiwi` 的按钮文案是「More upload actions」，`fileshot.io` 是「Encrypted Upload」——都带 `upload`，在 `plan_validator` 的关键词组里直接拿到 `submit` 角色，`_pick_submit` 的旧排除项（file picker / chrome / dialog / consent）一条都不命中。

修法两条腿：

1. **属性腿（优先级最高）**：`role=menu|menuitem|menubar|switch|tab|combobox`，或存在非空 `aria-haspopup|aria-expanded|aria-pressed` → 直接排除。R6 批 3 的 `#send-file aria-haspopup="menu"`（文案「Send a file」，不含任何菜单词）就是靠这条拦住的。
2. **文案腿**：`menu/options/more/actions/mode/encrypted/settings/manage`（含中文「菜单/更多/选项/设置/管理/模式」）作为**子串**匹配 `label + text + aria-label + id + name`。用子串不用分词，是因为 `#modeUpload` 小写后是 `modeupload`，分词切不开。

代价与边界：`_MENU_WORDS` 是宽口径，理论上会误伤"Upload more files"这类文案——但那种按钮本来也是"再加一个文件"，不该当提交。真正的 `Upload` / `Send` / `Start transfer` / `Poursuivre` / `Create link` 在测试里都验证过仍被选中。

`_pick_start_button` 用同一套判断：菜单触发器同样可能命中 `start/send/upload` 词。

---

## 3. frame 读不到：为什么必须单独记

旧链路：`browser.observe()` 把读不到的 frame 写进 `snapshot.unsupported`（`FRAME_EVALUATE_FAILED: frame 'iframe >> iframe' 无法读取，内部控件未纳入`），但规划只看到"没有 file input"，于是 `skip_reason=NO_UPLOAD_ENTRY` → 导出落 `L0`。

后果：**"156 个站里有多少真的没有上传入口"被系统性高估**，而且这类站点在上传批次永远不会被复核（`L0` 不进入上传候选）。

新链路：

```
snapshot.unsupported 含 FRAME_EVALUATE_FAILED / 无法读取
  → plan_upload: skip_reason = TOOL_FRAME_ERROR, details.frame_errors = [...]
  → train.py:    status = failed, error_code = TOOL_FRAME_ERROR
  → export_eval: level = TOOL（不是 L0）
```

**只有「页面上确实没有文件框、且没有任何 frame 读取失败」才是纯净 `NO_UPLOAD_ENTRY`**，才落 `L0`。历史批次不用重跑：导出会看 `item.error` / `detail.note` 里有没有 frame 文案，有就按 `TOOL_FRAME_ERROR` 记（`_has_frame_error()`）。

---

## 4. 批 3 重导（口径修正落地）

```bash
python scripts/export_eval.py \
  --checkpoint .../r6/plan_batch03/runs/20261208-234741-b5d6/batch_checkpoint.json \
  --out-dir    .../runs/20261208-234741-b5d6 \
  --expect-rows 20 --head 62e3032 --exit-ip 2400:6000:281:4569:2933:19:6656:d214
```

| 项 | 重导前 | 重导后 |
| --- | --- | --- |
| level | `L1 17 / L0 3` | **`L1 17 / L0 2 / TOOL 1`** |
| reason | `PLANNED 17 / NO_UPLOAD_ENTRY 3` | `PLANNED 17 / NO_UPLOAD_ENTRY 2 / TOOL_FRAME_ERROR 1` |
| `row` | 40..59 | 40..59（不变） |
| `evidence` | 20/20 相对路径 | 20/20（不变） |

改判的只有 `everytransfer.com`（seq 47）：`L0` → `TOOL`，`reason` → `TOOL_FRAME_ERROR`，**站点结论从"没有上传入口"变成"工具没读到内嵌 iframe"**。

三批覆盖复跑：`60 行 / 序号 1..59 连续 / seq 20 复测 / 下一批 60` —— `level` 变化不影响覆盖。

---

## 5. 测试

| 用例 | 断言 |
| --- | --- |
| file.kiwi 风格（`#upload-more-trigger`「More upload actions」） | 0 click、`submit_strategy=none`、`NO_SUBMIT_CONTROL` |
| fileshot 风格（`#modeUpload`「Encrypted Upload」） | 0 click、`submit_strategy=none` |
| 真 submit（`#go`「Upload」，在 form 内） | 恰好 1 步 click，指向 `#go`，`strategy=submit` |
| `aria-haspopup=menu`（文案「Send a file」无菜单词） | 属性被采集为 `menu`，0 click |
| 合成快照 + `FRAME_EVALUATE_FAILED` | `skip_reason=TOOL_FRAME_ERROR`、`frame_errors` 非空 |
| 导出三态 | `TOOL_FRAME_ERROR`→TOOL；老数据（`NO_UPLOAD_ENTRY`+frame 文案）→TOOL；纯净 `NO_UPLOAD_ENTRY`→L0；`counts={TOOL:2, L0:1}` |

本地：只连 `127.0.0.1` 临时 HTTP 服务 + 临时 checkpoint，不联网、不读生产数据。

---

## 6. 门禁

```bash
python -m training.workflow --mode acceptance --output-dir <私有>/t14/acceptance
```

| 项 | 结果 |
| --- | --- |
| 自测 | **212/212**（`tests.actual = expected = 212`） |
| 独立契约 | **12/12** |
| 工作流自测 | **6/6** |
| 阶段 | **22 个全 passed**（20 组自测 + contracts + workflow-tests） |
| 退出码 / 发布 | `0` / `release=true`、`limitations=[]` |
| 耗时 | 9m44s |
| 证据 | `E://desk//爬虫//测试准备//t14//acceptance//20261209-000630-b323563f//workflow.json` |

分组计数：`check_t14` 6/6、`check_t13` 13/13、`check_t13c` 6/6、`check_t10` 7/7、`check_planner` 20/20、`check_browser` 10/10（其余未变）。

---

## 7. 未做

- **没有 commit / push**：改动全在工作区。提交后协议 §8 的 B4 要改成新 hash。
- **没有联网跑公网站点**：`file.kiwi` / `fileshot.io` / `everytransfer.com` 只用本地样例页与合成快照覆盖，真实站点留到批 4 观察（若 `file.kiwi` 真上传，应该看到"选择即上传"而不是点菜单）。
- **`_MENU_WORDS` 的宽口径风险未在真实站点上量化**：如果后续发现真 submit 被误伤（例如某站按钮就叫 "Upload more"），按站点记录再收窄，不预先加更多词。

---

## 8. 文件清单（工作区，未提交）

| 文件 | 性质 | 内容 |
| --- | --- | --- |
| `training/browser.py` | 改 | `sbDescribe` 采 `role`/`aria_haspopup`/`aria_expanded`/`aria_pressed`；`_control_from_raw` 写进 `extra` |
| `training/analyzer.py` | 改 | `_MENU_WORDS`/`_MENU_ROLES`/`_is_menu_like()`，两个 picker 接入；`plan_upload` 收 frame 失败 → `TOOL_FRAME_ERROR` |
| `training/train.py` | 改 | `TOOL_FRAME_ERROR` → `status=failed` + `error_code`（单站与 batch 两条路径） |
| `training/models.py` | 改 | `ERROR_CODES` 加 `TOOL_FRAME_ERROR` |
| `scripts/export_eval.py` | 改 | `REASONS`/`TOOL_CODES` 加 `TOOL_FRAME_ERROR`；`_has_frame_error()` 回溯老数据；`NO_UPLOAD_ENTRY` 仅在纯净时落 L0 |
| `training/tests/check_t14.py` | **新** | 6 项 |
| `training/workflow.py` | 改 | `SUITES` 加 `t14`；分母 206 → 212 |
| `README.md` / `training/README.md` / `training/WORKFLOW.md` / `docs/AGENT_PLAN.md` / `skills/file-share-training/SKILL.md` | 改 | 分母与套件数同步（212 / 20 组） |
| `docs/FIXES_T14.md` | **新** | 本文 |

已安装 skill `~/.codex/skills/file-share-training` 需重新同步（SKILL.md 有改动）。

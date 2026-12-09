# T19：入口链接校验、near_file 收紧、contains_file、0 文件框重观察、L0 note

**日期** 2026-12-09　**基线** `5a5497f`（T18 已提交）　**改动** 8 改 2 新，全部留在工作区

---

## 1. 要解决的问题（R6 批 8 暴露）

| 编号 | 站点 | 现象 | 真实原因 |
| --- | --- | --- | --- |
| F-R6-19 | `sharebeam.net`（seq 154） | 计划点进 `/heic-to-jpg`，用转换器的 `#hjFile` 当上传框，再点「Suggest」 | 工具菜单卡片的文案带 "upload"（"no upload limit"），路径才是硬信号，旧逻辑只看文案 |
| F-R6-20 | 同上 | `#sgBtn`（`aria-label="Send a suggestion"`，右下角浮标）被当提交 | `aria` 里的 `send` 命中 submit 组；`sbNearFile` 把 `<body>` 当容器，全站文件框都算「邻近」 |
| F-R6-21 | `uploadzipfile.com`（seq 141） | `click_start` 选了 `div[aria-label="Upload a ZIP file"]` | 该 `div` 内部就是 `input[type=file]`（dropzone 本体），旧逻辑没看「控件自身含文件框」 |
| F-R6-22 | `veilshare.com` / `u.ua` | 静态页各有 2 个隐藏 file input，观察是 0 → L0 | 首帧还没挂上传区；没有「等一下再看」的机制 |
| F-T18-01 | 导出 | `L0` 的语义只写在文件里，`eval.json` 的 `note` 空着 | 下游无法从产物判断「没观察到入口」≠「站点不支持」 |

---

## 2. 入口链接校验（F-R6-19）

`_pick_entry_link` → **`_pick_entry_links`**（返回排序后的候选列表，最多 3 个）：

```python
_TOOL_PATH_WORDS = ("heic", "convert", "converter", "compress", "compressor", "pdf",
                    "jpg", "jpeg", "png", "webp", "gif", "svg", "video", "audio",
                    "mp4", "mp3", "qr", "generator", "resize", "extract", "editor",
                    "merge", "split", "unzip", "zip-to", "to-jpg", "to-pdf",
                    "to-png", "tool", "tools", "calculator", "viewer", "player")
_ENTRY_HREF_WORDS = ("upload", "send", "share", "drop", "transfer")
```

三条规则：

1. **路径**命中工具页词 → 直接丢弃（**只按路径**判：文案里出现 "convert" 的入口仍可能是真上传页，例如 "Convert & share files"）；
2. 路径命中上传词，**或**文案命中入口动作词 → 才算候选；
3. 排序：路径命中（+2）> `upload_trigger` 角色（+1）> 文案命中（+0.5），同分取路径更短的。

`_discover_upload_page` 改成**最多试 3 个**，每次点击后**必须出现 `input[type=file]`** 才采纳：

```
点击 → 观察 → 有文件框？ → 采纳（route 记 from/to/via）
             └ 没有 → route 记 {rejected: true, reason: NO_FILE_INPUT} → 回退入口页试下一个
全失败 → 原快照（→ NO_UPLOAD_ENTRY + entry_unobserved=true）
```

被拒的尝试写进 `planning.entry_attempts`（`CLICK_FAILED` / `NO_FILE_INPUT`），
报告里能区分「试了 3 个都不行」和「压根没有入口候选」。

**真实站点结果**：`sharebeam.net` 的入口变成 「📤 File Sharing / Send files between…」→ `https://sharebeam.net/beam`
（标题 "Free Local File Sharing Room"），上传框 `#fileInput`，计划 5 步、`submit_strategy=none`。

---

## 3. near_file 收紧（F-R6-20）

`sbNearFile` 原本：

```js
if (el.parentElement.querySelector('input[type=file]')) return true;
if (parent.parentElement.querySelector('input[type=file]')) return true;
```

`#sgBtn` 是 `<body>` 的直接子节点，而全站文件框也在 body 下 → 返回 true，绕过 T17 表单归属检查。

现在：

| 规则 | 说明 |
| --- | --- |
| `position:fixed` → **false** | 视口浮标（建议/客服/主题切换）不是上传控件 |
| form 内有文件框 → true | 与原逻辑一致 |
| 父/祖父节点有文件框 → true | 保持原有「同一上传容器」语义 |
| 父/祖父是 `body`/`html` | **只在文件框也是它的直接子节点时**才 true（极简页面：`<body><input type=file><button>Upload</button></body>`），否则 false |

最后一条是必须的折中：完全禁止 body 会打断 `check_batch` / `check_replay` 的 `/click.html`
（文件框与按钮都是 body 直接子节点，是**合法**的极简上传页）。

另外 `_CONTACT_WORDS` 补 `suggest` / `suggestion` / `idea` / `bug report` / `建议`，
与 T17 的联系/反馈类同组排除——这是第二道防线（即使近邻判定失效也不会点它）。

---

## 4. contains_file（F-R6-21）

`sbDescribe` 新增两个字段：

```js
contains_file: el.querySelectorAll('input[type="file"]').length,
fixed_position: window.getComputedStyle(el).position === 'fixed',
```

`_pick_submit` / `_pick_start_button` 均加：

```python
if int(control.extra.get("contains_file") or 0) > 0:
    continue   # dropzone / picker 本体，点它只会再开文件选择框
```

**真实站点结果**：`uploadzipfile.com` 计划从 5 步（`click div[aria-label="Upload a ZIP file"]`）
变成 **4 步**（navigate → upload_file → wait → extract_link），`submit_strategy=none`。
计划 note 写「仅识别到邮件发送渠道（ZIP too big for email），未点击」——那句是页脚文案链接，
不影响步骤，只是 note 偏长。

---

## 5. 0 文件框重观察（F-R6-22）

`plan_upload` 在入口发现之前：

```python
if session is not None and snapshot.file_inputs_total == 0:
    session.page.wait_for_timeout(1000)
    again = session.observe(settle=True)
    if again and not again.error and again.file_inputs_total:
        snapshot = again; candidates = CandidateSet.from_snapshot(snapshot, "upload")
        reobserve = "file_inputs_appeared"
    else:
        reobserve = "still_zero"
```

`planning.reobserve` 记录结果。

**真实站点结果**：`veilshare.com` / `u.ua` 仍是 `still_zero`，但这次拿到了**原因**：

| 站点 | `title` | `control_count` | 判断 |
| --- | --- | ---: | --- |
| `veilshare.com` | `Just a moment...` | 3 | Cloudflare 挑战页 |
| `u.ua` | `Перевірка безпеки`（安全检查） | 3 | 同类挑战页 |

所以这两个 `L0` 是「**被挑战页挡住**」，不是「站点没有上传入口」——`entry_unobserved=true` 正是为这种情况留的。
新问题 **F-R6-23**：挑战页目前没有专门标记（既不是 `AUTH_REQUIRED`，也没有 `CAPTCHA_REQUIRED` 证据），
建议 T20 在观察里识别 `Just a moment` / `Checking your browser` / `Перевірка безпеки` 这类标题，
记 `challenge_page=true`；是否改判 `BLOCKED`（人机验证）需要你定口径。

---

## 6. 导出补 `entry_unobserved`（F-T18-01）

`export_eval.py` 在行构建后统一补：

```python
row["_entry_unobserved"] = (row["level"] == "L0" and row["reason"] == "NO_UPLOAD_ENTRY")
```

JSON `note` 三个固定标记：`evidence_missing=true` / `shadow_possible=true` / `entry_unobserved=true`。

**重导批 1–8**：8 份 `eval.csv` **逐字节不变**（note 只在 JSON），`level` / `reason` / `evidence` 全部不变。
JSON 抽查：

| 批 | L0 行 | 带 `entry_unobserved=true` | 非 L0 误带 |
| --- | ---: | ---: | ---: |
| 1 | 1 | 1 | 0 |
| 2 | 5 | 5 | 0 |
| 3-HK | 3 | 3 | 0 |
| 4 | 4 | 4 | 0 |
| 5 | 7 | 7 | 0 |
| 6 | 7 | 7 | 0 |
| 7 | 3 | 3 | 0 |
| 8 | 6 | 6 | 0 |
| **合计** | **36** | **36** | **0** |

覆盖表重跑不变：`157 行 / unique 156 / 1..156 缺号 0 / L1 115 · L0 36 · ENV 4 · TOOL 1`。

---

## 7. 测试 `check_t19`（7 项）

| # | 用例 | 断言 |
| --- | --- | --- |
| 1 | 工具页入口 + 真入口 | `_pick_entry_links` 不含 `/heic-to-jpg`；计划只点 `#up`；`entry_attempts` 为空 |
| 2 | 第一入口没文件框 | 回退到第二个，`entry_attempts[0].reason=NO_FILE_INPUT` 且 `via` 指向被拒的那个 |
| 3 | 所有入口都失败 | `NO_UPLOAD_ENTRY` + `entry_unobserved=true` + `entry_attempts` 非空 |
| 4 | `position:fixed` 的「Send a suggestion」 | 快照里 `near_file=false`、`fixed_position=true`；提交是 `#go` |
| 5 | dropzone（`contains_file=1`） | `submit_strategy=none`，计划里没有点 `#dz` |
| 6 | 700ms 后插入隐藏文件框 | 首帧 0 → `reobserve=file_inputs_appeared`、`file_inputs_total=1`、有 `upload_file` 步 |
| 7 | 导出 note | L0 行 note 含 `entry_unobserved=true`，TOOL 行不含 |

写测试时踩了三个坑并当场修正：

1. fixture 的 `href="/upload-page"` 与 fixture 键 `/upload-page.html` 不一致 → 404 → 空页面 → 误判「没有文件框」；
2. 两个候选的分数相同、靠「路径更短」排序，测试原本依赖了一个不稳定的顺序 → 改成两个语义相同的候选（`/sendx` vs `/uploadx`），用路径长度定序；
3. `snapshot.controls` 是 `ControlInfo`，测试里误写成 `c.control.id`。

**既有断言只改了一条**：`check_t13` 的 `case_evidence_batch_fallback` 原断言 `note == ""`，
T19 后该行是 `L0/NO_UPLOAD_ENTRY`，note 必须是 `entry_unobserved=true` —— 改成**精确匹配**新值
（不是放宽成 `in` 或跳过）。其余 `check_planner/t09/t10/t13c/t14/t15/t16/t17/t18/batch/replay` 全部原样通过。

---

## 8. 门禁

```bash
python -m training.workflow --mode acceptance --output-dir <私有>/t19/acceptance_r2
```

| 项 | 结果 |
| --- | --- |
| 自测 | **243/243** |
| 独立契约 | **12/12** |
| 工作流自测 | **6/6** |
| 阶段 | **27 个全 passed**（25 组自测 + contracts + workflow-tests） |
| 退出码 / 发布 | `0` / `release=true`、`limitations=[]` |
| 耗时 | 10m38s |
| 证据 | `E://desk//爬虫//测试准备//t19//acceptance_r2//20261209-200201-70ce3fbb//workflow.json` |

第一次门禁（`t19/acceptance/20261209-194528-e8aef13b`）失败在 `check_replay` / `check_batch` / `check_t13`：
前两个是 `sbNearFile` 误伤极简页面（已按 §3 的「body 直接子节点」例外修好），
第三个是 note 口径变化（已按 §7 更新精确断言）。修完重跑通过。

---

## 9. 文件清单（工作区，未提交）

| 文件 | 性质 | 内容 |
| --- | --- | --- |
| `training/browser.py` | 改 | `sbNearFile` 重写（fixed / body 例外 / 深度 ≤2）；`sbDescribe` 加 `contains_file`、`fixed_position`；`_control_from_raw` 同步 |
| `training/analyzer.py` | 改 | `_pick_entry_links`（工具页排除/排序）、`_discover_upload_page` 最多试 3 个且必须有文件框；`_CONTACT_WORDS` 补 suggest 类；两个 picker 排除 `contains_file>0`；`plan_upload` 加 1s 重观察；`planning_evidence` 加 `reobserve` / `entry_attempts` |
| `scripts/export_eval.py` | 改 | L0/NO_UPLOAD_ENTRY 统一补 `entry_unobserved=true` note |
| `training/tests/check_t19.py` | **新** | 7 项 |
| `training/tests/check_t13.py` | 改 | `case_evidence_batch_fallback` 的 note 断言按新口径精确匹配 |
| `training/workflow.py` | 改 | `SUITES` 加 `t19`；分母 236 → 243 |
| `README.md` / `training/README.md` / `training/WORKFLOW.md` / `docs/AGENT_PLAN.md` / `skills/file-share-training/SKILL.md` | 改 | 分母与套件数同步（243 / 25 组） |
| `docs/FIXES_T19.md` | **新** | 本文 |

已安装 skill `~/.codex/skills/file-share-training` 需重新同步（SKILL.md 有改动）。

---

## 10. 仍 open / 未做

- **F-R6-23（新）**：Cloudflare / 安全检查挑战页没有专门标记（`veilshare.com`、`u.ua`）；是否判 `BLOCKED` 待定口径；
- `F-08-07`（启动按钮选中后重观察）、`F-08-10`（`extract_link` 排除原因落盘）仍 open；
- `uploadzipfile.com` 的 note 会带「邮件发送渠道（ZIP too big for email）」，是页脚文案链接被 `email_channels` 收进来，
  对步骤无影响，但 note 可读性差，可在 T20 收紧（渠道必须像按钮且不在页脚）；
- `sharebeam.net` 现在 `submit_strategy=none`（选择即上传），真上传阶段要验证选完文件是否自动开始；
- 入口最多试 3 个是经验值：如果某站前 3 个候选都是营销页，仍会落 L0，需要在 R7 的失败样本里回看。

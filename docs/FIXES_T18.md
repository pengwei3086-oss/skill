# T18：文件选择器合并串、disabled 提交就绪门、隐藏文件框、阿语/波斯语入口

**日期** 2026-12-09　**基线** `ea7c4ea`（T17 已提交）　**改动** 9 改 2 新，全部留在工作区

---

## 1. 要解决的问题

R6 批 7（序号 120–139，只读规划）暴露三件事：

| 编号 | 站点 | 现象 | 真实原因 |
| --- | --- | --- | --- |
| F-R6-14 | `transfernode.link`（seq 131） | 提交控件选了 `#pick-btn`，文案 `+` | 它是 `<button type="button" aria-label="Add files">`，**打开文件选择框**的入口；真提交是 `#send-btn`「Launch transfer」（选文件前 `disabled`） |
| F-R6-15 | `up6.cc`（seq 138） | 记 `NO_UPLOAD_ENTRY` / `L0`，`file_inputs=0` | 静态页有 5 个 `input[type=file]`（`#file1..#file4` 待 JS 展开、`#up6-bulk` 带 `hidden`）；入口按钮 `#up6-choose` 自身也带 `hidden`，文案是阿语「أضف ملفات」 |
| 同批观察 | `up6.cc` | 观察语言 `en`、title `Just a moment...` | 浏览器拿到的是 **Cloudflare 挑战页**（3 个控件、0 文件框），不是站点原页 |

`F-R6-14` 的根因不是词表漏了 `add files`，而是**三处规则叠加**：

1. `KEYWORDS["upload"]` 里有 `"add file"` → `aria-label="Add files"` 命中 → 控件拿到 `upload_trigger` 角色；
2. T15 允许 `upload_trigger`**单独**当提交（要求 `control_type=="button"` 且非导航），`type="button"`、无 href → 通过；
3. `_is_file_picker(candidate.label)` 本可拦住 `add file`，但 `Candidate.label` 取 ``text or aria_label or ...``，
   这里 `text="+"`，`aria-label` 根本没进判定 → 漏。

---

## 2. 文件选择器：判据改成合并串

```python
def _picker_blob(candidate) -> str:
    control = candidate.control
    return " ".join(
        part for part in (control.text, control.aria_label, control.label, control.name, control.id)
        if part
    ).lower()
```

`_pick_submit` / `_pick_start_button` 都从 `_is_file_picker(candidate.label)` / `_is_file_picker(text)`
改为 `_is_file_picker(_picker_blob(candidate))`。

`_FILE_PICKER_WORDS` 补：`add files`、`choose files`、`pick file(s)`、`add more file`、`添加文件/添加檔案`、
`добавить файл`、`ajouter un fichier`、`añadir archivo`、`datei hinzufügen`、`aggiungi file`、
`أضف ملفات`、`إضافة ملفات`、`اختر ملفات`、`افتح`、`افزودن فایل`、`انتخاب فایل`。

**为什么不用否定式补丁**：`#pick-btn` 的 `text` 是 `+`，任何只看 `text`/`label` 的规则都抓不到语义；
只要判据仍是单字段，下一种写法（纯图标按钮、`aria-labelledby`）还会漏。

验证（真实站点，只读重规划）：`transfernode.link` 的提交从 `#pick-btn`「+」变成 **`#send-btn`「Launch transfer」**。

---

## 3. disabled 提交：规划照做，执行等启用

- `KEYWORDS["submit"]` 加短语 `launch transfer`（**不单放 `launch`**，避免命中「Launch app」这类营销按钮）；
- `_rule_upload_steps` 选中提交后记 `submit_disabled_at_plan=bool(control.disabled)`，进 `planning_evidence`；
- 执行器 `_dispatch_step` 在 `_guard_submit_form` **之前**加 `_guard_submit_enabled`：

```python
SUBMIT_ENABLED_WAIT_MS = 3000
def _guard_submit_enabled(session, step) -> None:
    deadline = time.time() + SUBMIT_ENABLED_WAIT_MS / 1000.0
    while True:
        state = check_submit_enabled(session, step.selector, step.frame)
        if not state.get("found"):
            return                      # 控件不在 → 让正常点击报 LOCATOR_NOT_FOUND
        if state.get("enabled"):
            return
        if time.time() >= deadline:
            raise _submit_disabled_error(step.selector, SUBMIT_ENABLED_WAIT_MS)
        session.page.wait_for_timeout(150)
```

`SUBMIT_CONTROL_DISABLED` 不在 `TRANSIENT_CODES` → **不重试、停站**，导出映射 `TOOL`。

---

## 4. 隐藏文件框：可用，且不再当“没有入口”

| 层 | 改动 |
| --- | --- |
| `PageSnapshot` | 新增 `file_inputs_total`（含 `hidden`）与 `file_inputs_visible` 两个属性 |
| `_rule_upload_steps` | 唯一文件框里**优先可见**的；没有可见的就用隐藏的（`set_input_files` 不要求可见） |
| `_entry_condition` | 只有隐藏框时用 `element_hidden`，不再等永远等不到的 `element_visible` |
| `plan_upload` | `details` 写 `file_inputs_total` / `file_inputs_visible` / `file_input_hidden`；`NO_UPLOAD_ENTRY` 时标 `entry_unobserved=true` |
| `planning_evidence` | 上述四项全部进批次 `detail.planning`，报告可直接引用 |

真实站点验证：`transfernode.link` → `file_inputs_total=2 / visible=0 / file_input_hidden=true`，
计划第 2 步仍是 `upload_file #file-input`。

---

## 5. 阿语/波斯语入口词

| 词表 | 新增 |
| --- | --- |
| `_ENTRY_ACTION_WORDS` | `أضف`、`ملفات`、`إرسال`、`افزودن`、`بارگذاری`、`ارسال`、`فایل` |
| `KEYWORDS["entry"]` | 同上（另补 `رفع`/`تحميل` 已有） |
| `KEYWORDS["upload"]` | `أضف ملفات`、`رفع ملفات`、`بارگذاری`、`آپلود`、`افزودن فایل`、`انتخاب فایل` |
| `_START_WORDS` | `إرسال`、`أضف ملفات`、`بارگذاری`、`ارسال`、`آپلود` |

注意：`أضف ملفات` 同时命中 `upload` 与 `_FILE_PICKER_WORDS`，**选择器判定优先**（先 `_is_file_picker` 拦掉），
所以「添加文件」永远不会被当提交，这正是想要的优先级。

---

## 6. 真实站点只读重规划

出口 `16.162.212.72` / `loc=HK`（ipify + icanhazip + ifconfig + trace 一致），`--mode plan`，**0 上传**。

| 站点 | 批 7 计划 | T18 后 |
| --- | --- | --- |
| `transfernode.link` | `click #pick-btn`「+」 | **`click #send-btn`「Launch transfer」**，`submit_disabled_at_plan=true`，`file_input_hidden=true` |
| `up6.cc` | `NO_UPLOAD_ENTRY` / L0 | 仍是 `NO_UPLOAD_ENTRY`，但**原因变了**：这次浏览器拿到 `title="Just a moment..."`（Cloudflare 挑战页）、3 个控件、0 文件框 → `entry_unobserved=true` |

`up6.cc` 这一条很重要：它的 L0 **不是**“站点没有上传入口”，而是“这次被挑战页挡住”。
T18 不擅自把它改判 `BLOCKED`（没有 `CAPTCHA_REQUIRED` 的正向证据），但 `entry_unobserved=true`
让报告不能再把这类站算成“站点不支持”。

---

## 7. 测试 `check_t18`（6 项）

| # | 用例 | 断言 |
| --- | --- | --- |
| 1 | `#pick-btn` + `aria-label="Add files"` + `#send-btn`(disabled) | 只点 `#send-btn`；`pick-btn` 不在计划里；`submit_disabled_at_plan=true` |
| 2 | 隐藏文件框 + `Upload` | `total=1/visible=0/file_input_hidden=true`；导航条件 `element_hidden` |
| 3 | 阿语入口链接「أضف ملفات」→ 上传页 | 点入口、note 含「从首页进入上传页」、计划含 `upload_file` |
| 4 | 阿语 `#add`「أضف ملفات」+ `#send`「إرسال」 | 只点 `#send`；`#add` 被当选择器排除 |
| 5 | 600ms 后启用 / 永远 disabled | 前者通过；后者抛 `SUBMIT_CONTROL_DISABLED` 且消息含「未点击」 |
| 6 | 导出 `SUBMIT_CONTROL_DISABLED` | `level=TOOL`、`reason` 在枚举内 |

**没有改任何既有断言**：`check_t09/t10/t14/t15/t16/t17`、`check_planner` 全部原样通过。

---

## 8. 门禁

```bash
python -m training.workflow --mode acceptance --output-dir <私有>/t18/acceptance
```

| 项 | 结果 |
| --- | --- |
| 自测 | **236/236**（`tests.actual = expected = 236`） |
| 独立契约 | **12/12** |
| 工作流自测 | **6/6** |
| 阶段 | **26 个全 passed**（24 组自测 + contracts + workflow-tests） |
| 退出码 / 发布 | `0` / `release=true`、`limitations=[]` |
| 耗时 | 10m07s |
| 证据 | `E:\desk\爬虫\测试准备\t18\acceptance\20261209-183931-8b655146\workflow.json` |

分组计数：`check_t18` 6/6、`check_t17` 6/6、`check_t16` 6/6、`check_t15` 6/6、`check_planner` 20/20。

---

## 9. 文件清单（工作区，未提交）

| 文件 | 性质 | 内容 |
| --- | --- | --- |
| `training/browser.py` | 改 | `PageSnapshot.file_inputs_total` / `file_inputs_visible` |
| `training/analyzer.py` | 改 | `_picker_blob()`；`_is_file_picker` 调用点改合并串；词表补阿语/波斯语；隐藏框优先可见；`_entry_condition` 支持 `element_hidden`；`submit_disabled_at_plan` / `file_input_*` / `entry_unobserved` 进 details 与 `planning_evidence` |
| `training/plan_validator.py` | 改 | `KEYWORDS["submit"]` 加 `launch transfer`；`KEYWORDS["upload"]` / `["entry"]` 补阿语/波斯语 |
| `training/executor.py` | 改 | `_JS_SUBMIT_ENABLED`、`check_submit_enabled`、`_guard_submit_enabled`、`SUBMIT_ENABLED_WAIT_MS=3000`；dispatch 里先等启用再核表单 |
| `training/models.py` | 改 | `ERROR_CODES` 加 `SUBMIT_CONTROL_DISABLED` |
| `scripts/export_eval.py` | 改 | `REASONS` / `TOOL_CODES` 加 `SUBMIT_CONTROL_DISABLED` |
| `training/tests/check_t18.py` | **新** | 6 项 |
| `training/workflow.py` | 改 | `SUITES` 加 `t18`；分母 230 → 236 |
| `README.md` / `training/README.md` / `training/WORKFLOW.md` / `docs/AGENT_PLAN.md` / `skills/file-share-training/SKILL.md` | 改 | 分母与套件数同步（236 / 24 组） |
| `docs/FIXES_T18.md` | **新** | 本文 |

已安装 skill `~/.codex/skills/file-share-training` 需重新同步（SKILL.md 有改动）。

---

## 10. 仍 open / 未做

- `F-08-07`（启动按钮选中后重观察）、`F-08-10`（`extract_link` 排除原因落盘）仍 open；
- `#send-btn` 的 `submit_guard` 在真实站点上仍受 T17 的 `near_file`（DOM 邻近）判定约束：
  `transfernode` 的 `#send-btn` 与 `#file-input` 不同父级，执行期若报 `SUBMIT_FORM_MISMATCH`，
  那是**可追溯的真证据**（不是静默误点），届时应把 `_JS_SUBMIT_FORM` 的邻近判定从 `getBoundingClientRect`
  改成「同一上传容器内」；
- `up6.cc` 需要换时间/换出口再抓一次，确认 L0 是挑战页造成还是页面本身就这样；
- `tempfiles.xyz` 静态 403 同类问题，尚未有真实证据。

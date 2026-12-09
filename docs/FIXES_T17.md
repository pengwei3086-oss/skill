# T17：提交按钮的表单归属、联系/反馈类排除、守卫文案、R7 执行期护栏

**日期** 2026-12-09　**基线** `bafe5d7`（T16 已提交）　**改动** 11 改 2 新，全部留在工作区

## 1. 问题（R6 批 6 只读扫描发现）

| 编号 | 站点 | 现象 | 后果 |
| --- | --- | --- | --- |
| F-R6-12 | `secureeu.eu`(seq 100) | 选中 `#contactSubmit`「Send Message」 | 页面有 `#contactForm` / `#contactName` / `#contactEmail` / `#contactMessage`，真跑会把**联系消息发给站点** |
| F-R6-12 | `styloshare.com`(117) | 选中 `button[type=submit]`「Send Feedback」 | 该按钮在独立反馈 `<form>` 内，真跑会提交反馈 |
| F-R6-13 | `share2file.com`(109) | 提交文案记成「Select a file first」 | 守卫提示被当控件名，下游误读 |

根因不是“文案关键词缺失”：这两个按钮都是**真 submit**（`type=submit` 或 id 含 submit），
`in_form` 条件反而帮它们通过了——规划器只判断“在表单里”，没判断“这是**哪个**表单”。

## 2. 修复

### 2.1 采集表单归属（browser）

`sbDescribe` 新增四个字段，写进 `control.extra`：

| 字段 | 含义 |
| --- | --- |
| `form_has_file` | `el.closest('form').querySelectorAll('input[type=file]').length` |
| `form_id` / `form_action` | 所属 form 的 id / action（判断用途用） |
| `form_index` | form 在文档里的序号（-1 = 不在 form 内） |

### 2.2 规划期：表单归属是硬条件

`_pick_submit`：

```python
if control.extra.get("in_form"):
    if form_has_file <= 0:      # 联系/反馈表单的 submit 一律拒绝
        continue
elif not control.extra.get("near_file"):
    continue                    # 不在 form 内又挨不着文件框，不选
```

`_pick_start_button` 同样加这两条（首批修复时漏了，`check_t17` 第 2 项当场抓到：
`#cs`「Send Message」被 start 分支点掉了）。

**联系/反馈类文案**（`_is_contact_like`）：`contact`、`feedback`、`message`、`subscribe`、
`newsletter`、`login`、`sign in`、`signin`、`sign up`、`register`、`support`、`report`、
`enquiry`、`inquiry` + 中文（联系/反馈/留言/订阅/登录/注册/支持/举报/投诉）。
比对范围是「文案 + `form_id` + `form_action`」——`#contactSubmit` 这种 id 里就写着用途。

### 2.3 守卫文案

```python
_GUARD_RE = re.compile(r"(?:select|choose|pick)\s+(?:a\s+|your\s+|the\s+)?files?\b"
                       r"|no\s+files?\s+(?:selected|chosen)|please\s+select", re.I)
```

命中 → **不拒绝控件**，`_submit_text()` 改取 `aria-label` / `value` / `name` / `id`，
并置 `label_is_guard=True`（写进 `details` 与 `planning_evidence`）。
`share2file` 的 `#send` 现在记成 `"send"`，不再记「Select a file first」。

### 2.4 R7 执行期护栏

提交步骤带 `params={"submit_guard": True}`。执行器在 click 前调 `_guard_submit_form()`：

```
check_submit_form(session, selector, frame)
  → has_form 且 form_has_file > 0      ✅ 放行
  → 无 form 且 near_file（±300/600px）  ✅ 放行
  → 其余（含“无法复核”异常）           ❌ 抛 SUBMIT_FORM_MISMATCH，不点击
```

- 老计划兼容：note 以「提交上传」/「启动传输」开头的 click 也受护栏约束；
- `SUBMIT_FORM_MISMATCH` **不在** `TRANSIENT_CODES` 里 → 不重试，停该站；
- 新错误码已进 `models.ERROR_CODES`、导出 `REASONS`/`TOOL_CODES` → 落 `TOOL`。

## 3. 真实站点重规划（只读，0 上传）

出口 `16.162.212.72` / `loc=HK`（ipify + icanhazip + trace 一致；ifconfig 这次上游超时，不影响）。

| 站点 | 批 6 计划 | 重规划后 |
| --- | --- | --- |
| `secureeu.eu` | `click #contactSubmit`「Send Message」 | **无 click**（`NO_SUBMIT_CONTROL`），4 步 |
| `styloshare.com` | `click button[type=submit]`「Send Feedback」 | **无 click**（`NO_SUBMIT_CONTROL`），4 步 |
| `share2file.com` | `click #send`「Select a file first」 | `click #send`「**send**」，`label_is_guard=true` |

前两站不再点联系/反馈表单；第三站控件没变（它不在 form 内、紧邻文件框），只是文案修正。
证据：`r6/replan_t17_forms/<domain>/runs/<run_id>/`。

## 4. 测试（新增 `training/tests/check_t17.py`，6 项）

1. 双 form（联系 + 上传）→ 只点上传 form 的 `#up`，`form_has_file=1`；
2. 只有联系 form、文件框在 form 外 → 0 click、`NO_SUBMIT_CONTROL`；
3. 守卫文案：`Select a file first` + `aria-label="Send files"` → `submit_text="Send files"`、`label_is_guard=true`、`control_name` 同步；
4. 真 submit（`#go`「Upload」）仍选中，不标守卫；
5. 执行期护栏：`#contact-submit` 抛 `SUBMIT_FORM_MISMATCH`（消息含“未点击”），`#up` 通过；
   `_is_submit_click` 认 `params.submit_guard` 与老计划 note 前缀，普通导航 click 不误判；
6. 导出：`SUBMIT_FORM_MISMATCH` → `TOOL`，reason 在枚举内。

分母 224 → **230**（23 组），同步 `workflow.py`、`README.md`、`training/README.md`、
`training/WORKFLOW.md`、`docs/AGENT_PLAN.md`、`skills/file-share-training/SKILL.md`。

## 5. 协议

| 位置 | 改动 |
| --- | --- |
| §2 | 新增「提交控件的表单归属（T17 起，硬规则）」表：form 内必须 `form_has_file>0`、多 form 时非文件 form 的 submit 一律拒绝、无 form 必须 `near_file`、contact 类排除、守卫文案只改记录不拒绝；附 R7 护栏说明 |
| §3 | `reason` 枚举加 `SUBMIT_FORM_MISMATCH` |
| §5 | 新增停止规则行：命中 `SUBMIT_FORM_MISMATCH` → 停站、不重试、判 `TOOL` |
| §8 | commit 行标注「T17 在工作区，提交后改新 hash」 |

## 6. 门禁

（结果见 §6.1）

### 6.1 结果

```bash
python -m training.workflow --mode acceptance --output-dir <私有>/t17/acceptance
```

| 项 | 结果 |
| --- | --- |
| 自测 | **230/230**（`tests.actual = expected = 230`） |
| 独立契约 | **12/12** |
| 工作流自测 | **6/6** |
| 阶段 | **25 个全 passed**（23 组自测 + contracts + workflow-tests） |
| 退出码 / 发布 | `0` / `release=true`、`limitations=[]` |
| 耗时 | 10m08s |
| 证据 | `E:\desk\爬虫\测试准备\t17\acceptance\20261209-165803-22e6b3bd\workflow.json` |

分组计数：`check_t17` 6/6、`check_t16` 6/6、`check_t15` 6/6、`check_t14` 6/6、`check_t13` 13/13（其余未变）。

## 7. 文件清单（工作区，未提交）

| 文件 | 性质 | 内容 |
| --- | --- | --- |
| `training/browser.py` | 改 | `sbDescribe` 采 `form_has_file` / `form_id` / `form_action` / `form_index`；`_to_control` 写进 extra |
| `training/analyzer.py` | 改 | `_CONTACT_WORDS` / `_is_contact_like`、`_GUARD_RE` / `_is_guard_label` / `_submit_text`；两个 picker 接入表单归属与 contact 排除；提交 click 带 `submit_guard`；`planning_evidence` 加 `label_is_guard` / `form_has_file` |
| `training/executor.py` | 改 | `_JS_SUBMIT_FORM`、`check_submit_form`、`_guard_submit_form`、`_is_submit_click`；click 前调用；`SUBMIT_FORM_MISMATCH` |
| `training/models.py` | 改 | `ERROR_CODES` 加 `SUBMIT_FORM_MISMATCH`；`ACTION_PARAMS["click"]` 允许 `submit_guard` |
| `scripts/export_eval.py` | 改 | `REASONS` / `TOOL_CODES` 加 `SUBMIT_FORM_MISMATCH` |
| `training/tests/check_t17.py` | **新** | 6 项 |
| `training/workflow.py` | 改 | `SUITES` 加 `t17`；分母 224 → 230 |
| `README.md` / `training/README.md` / `training/WORKFLOW.md` / `docs/AGENT_PLAN.md` / `skills/file-share-training/SKILL.md` | 改 | 分母与套件数同步（230 / 23 组） |
| `docs/FIXES_T17.md` | **新** | 本文 |

私有包：`r6/R6_batch06.md` 补记、`r6/00_egress_t17_replan.log`、`r6/replan_t17_forms/`；
协议 §2/§3/§5/§8 已同步。

已安装 skill `~/.codex/skills/file-share-training` 需重新同步（SKILL.md 有改动）。

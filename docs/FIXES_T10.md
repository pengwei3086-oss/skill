# T10 交付记录：缺提交控件时的启动点击与规划证据落盘（F-08-03 / 04 / 05 / 06）

**日期** 2026-12-07　**基线** HEAD `c337125`（T09 已提交）　**范围** 规则规划路径（`analyzer` 的提交/启动控件挑选）+ `run_summary` 记录 + 导航重试，不改执行器动作语义，不联网跑公网站点
**证据来源** R3 复测（`E:\desk\爬虫\测试准备\r3\R3_结果.md`）：4 站 0 全链路通过，且 3 站不是死在选择器上

## 1. 现场：选择器已经好了，卡在「没人点开始」

T09 之后选择器问题消失（`#pl_container > div:nth-of-type(3) > input`、`#add_files_btn` 都稳定），但 R3 的两站跑成了这样：

| 站点 | 现象 | 根因 |
| --- | --- | --- |
| grosfichiers.com | `upload_file` 成功（210ms），页面日志 `Fichiers transférés : 0/1`，截图停在第 2 步「Démarrez le transfert」+「Poursuivre」；`extract_link` 等 30s 超时 → `LINK_NOT_FOUND` | 站点不自动上传，必须点「Poursuivre」；该文案不在 `submit` 关键词里，`_pick_submit` 返回 `None`，旧逻辑只写 `submit_missing` 然后干等 |
| wdho.ru | `upload_file` 成功（202ms），快照仍停在落地页「Начать загрузку」；取链 60s 超时 | 同上：`начать` 不在 `submit` 关键词里 |
| largefile.com（第 21–40 行筛选） | 计划里的 click 指向 `#rgpd_ok_btn`（文案 "Continue"） | GDPR 弹窗按钮同时命中 `submit` 关键词，且与文件框同容器 → 位置过滤挡不住 |
| 全部 | `submit_missing` / `selector_stability` 只有内存里的 `details` 和 `seq.note`，`run_summary.json` 里查不到 | 规划证据没落盘，R3 的表是从「计划里有没有 click 步」反推的 |

## 2. 改动

| 文件 | 改动 |
| --- | --- |
| `training/analyzer.py` | 新增 `_START_WORDS`（start / send / upload / transfer / share / poursuivre / démarrer / commencer / lancer / начать / загрузить / отправить / 开始上传…）与 `_CONSENT_WORDS`（consent / agree / accept / cookie / gdpr / privacy / terms / cancel / close …） |
| 同上 | 新增 `_pick_start_button(candidates, file_input)`：只认 `control_type == "button"`（覆盖 button / input[type=submit\|button] / [role=button]），要求可见、唯一、未禁用、同 form 或 `near_file`、不在 chrome/heading、不在对话框/cookie banner 内（`in_dialog`）、文案命中 `_START_WORDS` 且不命中 `_CONSENT_WORDS`；多个候选取 `1 + 0.5×命中词数 + 3(near_file) + 2(in_form)` 最高者 |
| 同上 | `_rule_upload_steps`：`submit is None` 时先试 `_pick_start_button`，命中则补一步 click（note 为「启动传输（未识别到独立提交控件，点一次启动按钮）」）；仍未命中才保持原样并写 `submit_missing=NO_SUBMIT_CONTROL`；`details` 统一带 `submit_strategy`（`submit` / `click_start` / `none`）、`submit_selector`、`submit_text` |
| 同上 | `_pick_submit`：追加 `in_dialog` 与 `_CONSENT_WORDS` 排除（F-08-05） |
| 同上 | 新增 `planning_evidence(outcome)`：把 `submit_missing`/`submit_strategy`/`submit_selector`/`submit_text`/`appeared_after_select`/`selector_stability`（含 `unstable` 列表）整理成可落盘的小字典 |
| `training/plan_validator.py` | 新增 `start_trigger` 关键词组与角色（score 3.5）。**故意不并入 `submit`**：这类按钮不给 `submit` 角色，只在「没有提交控件」时才由 analyzer 用来补一次有界点击；不落到候选集里会被 `validate_plan` 判成「编造定位器」 |
| `training/browser.py`（页面内 JS） | 新增 `sbInDialog(el)`：`<dialog>`、`[role=dialog\|alertdialog]`、id/class/aria-label 含 cookie/consent/gdpr 的容器 → 判为对话框内（跳过 body/html 自身，避免整页误伤）；`sbDescribe` 输出 `in_dialog`，经 `_to_control` 写进 `ControlInfo.extra` |
| `training/browser.py`（导航） | 新增 `_should_retry_nav()` / `_goto_once()` / `_nav_with_retry()`：超时或连接层错误时按 **3 倍超时再试一次**（有界，最多两次），置 `nav_retry=True`、`nav_attempts=2`；`SessionManager.open` 与 `BrowserSession.goto` 共用。证书/域名/URL/被中止类错误（`ERR_CERT_*`、`ERR_NAME_*`、`ERR_INVALID_URL`、`ERR_ABORTED`…）不重试——重试也不会好。默认 `nav_timeout_ms` **保持 12s 不变**（二选一里选了「重试」） |
| 同上 | 新增 `BrowserSession._replace_page()`：重试前在同一条 context 里换新 page（Cookie/存储保留、重新挂 download 监听） |
| `training/executor.py` | `train_upload` 的 `result["planning"]` 追加 `planning_evidence()` 与 `nav_retry`/`nav_attempts`；`page_error` 早退分支也带 `nav_retry`，能区分「一次就挂」和「重试后仍挂」 |
| `training/train.py` | plan 模式 `train_one` 写 `result["planning"]`；plan 批次 item detail 带 `planning`；full 批次 `_detail_from_upload` 把 `up["planning"]` 并入 detail |
| `training/tests/check_t10.py` | 新增 6 项正反例 |
| `training/workflow.py` | `SUITES` 加 `t10`；`EXPECTED_TOTALS.tests` 166 → **172** |
| `README.md`、`training/README.md`、`training/WORKFLOW.md`、`docs/AGENT_PLAN.md`、`skills/file-share-training/SKILL.md` | 组数 15 → 16、分母 166 → 172 |
| `docs/issues.json` | 新增 F17（F-08-03）、F18（F-08-04）、F19（F-08-05）、F20（F-08-06） |

### 为什么重试要换 page

同一个 page 上「超时后立刻再 goto」实测必失败：上一次导航还挂在浏览器里，第二次 goto 会被立刻中止，错误是 `net::ERR_ABORTED`（不是超时）。本地试过三种绕法：

| 做法 | 结果 |
| --- | --- |
| 直接再 goto | `Error: Page.goto: net::ERR_ABORTED` |
| `window.stop()` 后再 goto | `Navigation to "…" is interrupted` |
| `wait_for_timeout(500)` 后再 goto | `net::ERR_ABORTED`（慢站会一直挂着，等不到头） |
| **换新 page 再 goto** | **200，0.01s** |

所以重试走 `_replace_page()`。代价是重试会丢掉旧 page 上的页面状态（Cookie 在 context 上，不受影响）。

## 3. 测试

`python -m training.tests.check_t10` → **6/6 通过**：

| 用例 | 断言 |
| --- | --- |
| F-08-03 启动按钮补点击 | `/poursuivre.html`（文件框 + `#go` "Poursuivre"，按钮在 `#panel` 内、不在 form）→ 计划出现 1 个 click，selector 含 `#go`，`submit_strategy=click_start`；动作顺序 `upload_file < click < extract_link` |
| F-08-05 cookie 按钮不点 | `/cookies-only.html`（"Accept cookies" 就在文件框旁边的 `.cookie-consent`，`near_file` 为真）→ 无 click，`submit_missing=NO_SUBMIT_CONTROL`、`submit_strategy=none` |
| F-08-03 无按钮不点（回归） | `/no-submit.html` → 无 click，仍写 `NO_SUBMIT_CONTROL` |
| F-08-04 run_summary 带 submit 字段 | 本地跑 `train_one` → `result["planning"]` 含 `submit_missing`/`submit_strategy`/`selector_stability`/`nav_retry`/`nav_attempts`，`status=planned` |
| F-08-05 对话框按钮不点 | `/dialog-continue.html`（`[role=dialog]` 里的 "Continue"，文案命中 `submit` 关键词、`near_file` 也为真）→ 无 click |
| F-08-06 导航超时重试一次 | 首次 300ms 超时（服务端故意 sleep 1.5s）→ 3× 重试拿到 200，`nav_retry=True`、`nav_attempts=2`；同时断言默认 `nav_timeout_ms == 12000`、`_should_retry_nav` 对超时/连接错误为真，对「browser closed」与 `ERR_CERT_AUTHORITY_INVALID` 为假 |

回归：`check_browser` 10/10、`check_planner` 20/20、`check_executor`、`check_downloader`、`check_t04` 14/14、`check_t05` 7/7、`check_t08` 6/6、`check_t09` 6/6 全部 exit 0。

**门禁**：`python -m training.workflow --mode acceptance` → **172/172 + 12/12 + 6/6**，18 阶段全 passed，exit 0、`release=true`、`limitations=[]`，耗时 8m58s
（证据 `E:\desk\爬虫\测试准备\r3\acceptance_t10b\20261207-221805-c70284c1\workflow.json`；`test_totals` 三项 `match: true`；`check_t10` 10.1s、6 passed、0 failed）。

## 4. 边界与未做

- **「点了还是没链接」不重试**：只点一次，取不到链接就是 `LINK_NOT_FOUND`，与任务单要求一致；不循环点。
- **`click_start` 只在没有提交控件时启用**：有 `submit` 角色时仍走原路径，避免一次流程点两次提交。
- **文案是白名单**：只认表里那些词，新语种/新说法仍会落回 `NO_SUBMIT_CONTROL`（行为等于 T09，不会更差）。
- **没做真实站点复测**：本轮不联网，grosfichiers / wdho 是否真的能通要等下一轮 R4 验证；只能确认计划形状对了。
- **`start_trigger` 角色会多进候选集**：分数 3.5，排在 upload/download/submit 之后、entry_link 之前，不改变既有用例的挑选结果（回归已验）。

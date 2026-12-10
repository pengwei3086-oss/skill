# T21 修复记录（R7 重测前）

**日期** 2026-12-09　**基线** `7caf1e6`（T19 已提交，T21 在工作区，提交后换 hash）
**触发** R7-A 一轮实跑 14 站：0 个 `L3-T`、11 个 `TOOL`、2 个 `L3-F`（人工直链）、1 个 `BLOCKED`
**范围** 只修工具侧判据；不改站点结论，不重跑 R7，不联网跑公网（测试只用 127.0.0.1 fixture）

---

## 1. 问题 → 改动

### F-R7-01 入口条件与真实页不符（P0）

R7-A 三个 `TIMEOUT`：

| 站点 | 计划期望 | 执行期实际 |
| --- | --- | --- |
| `securetransfer.fr` | `element_hidden #file-input` | 输入框是**可见**拖拽区 → 永远等不到 |
| `fstmp.com` | `element_hidden #file` | 同上 |
| `wdfiles.ru` | `element_visible #add_files_btn`，15s | 页面已渲染，15s 不够（慢站） |

**改动**

- `training/models.py`：新增条件类型 `element_present`（`target` 必填）与中文标签「元素已挂载」。
- `training/browser.py`：`wait_for` 支持 `element_present` → Playwright `state="attached"`（挂到 DOM 即成立，可见/隐藏都算）。
- `training/analyzer.py`：
  - `_entry_timeout_ms()` = `max(nav_timeout_ms, 30_000)`；
  - `_entry_condition(..., timeout_ms)`：只有隐藏文件框时用 `element_present`，其余分支超时统一取该值；
  - 上传/下载的 `navigate` 步 `timeout_ms` 同步取该值（旧值 15000 / 20000 不再写死）。

### F-R7-02 SPA 提交选错（P0）

R7-A 四个 `SUBMIT_FORM_MISMATCH`（`enviarchivos` / `khamli` / `share2file` / `snapshare`）：
计划把模式卡、导航语、结构兜底按钮当提交，T17 护栏只能拒点。

**改动**

- `training/analyzer.py`：
  - 新增 `_is_mode_control()`：排除 `role=tab/radio/switch`、文案命中 `create code` / `create link` / `segmented` / `select folder` / `drag and drop` / `drop files here`，以及「`share files` 与 `create`/`code`/`/` 同现」；`mode` 用词边界（不误伤 `model`）；守卫文案（`Select a file first`）**不**按模式排除。
  - `_pick_submit` / `_pick_start_button` 都加这道过滤。
- `training/executor.py`（`execute_sequence` 新增 `allow_reobserve`）：
  - 记录 `file_selected`；在提交 click 之前，若控件「不存在 / 仍 disabled / 不属于上传表单」，且本次执行**还没重观察过** → `session.observe(settle=True)` 一次，重新跑 `_pick_submit` / `_pick_start_button`，挑到可用控件就替换 selector；
  - **只观察，不调用 `upload_file`**（不会二次选文件）；一次执行最多一次；
  - 结果写进 `ExecutionResult.reobserve = {from,to,label,file_inputs,reason,ok}`。
- `training/train.py`：`run_batch_full` 与 full 的非批量路径传 `allow_reobserve=True`；`execute` 模式保持关闭。

### F-R7-05 链接校验（P0）

R7-A 的 `filexl` 抓到 `https://t.me/share/url?...`、`kipmi` 抓到 `/dashboard` 且 `extract_link` 记「成功」。

**改动（`training/executor.py`）**

- 新增 `_SOCIAL_HOSTS`（t.me / telegram / twitter / x.com / facebook / linkedin / wa.me / reddit / pinterest / vk / threads / bsky …），`_exclusion_reason` 先判社交域名。
- 新增 `_GENERIC_SEGMENTS`（dashboard / home / account / login / signin / signup / register / profile / settings / upload / admin / logout / help / faq / pricing / about / contact / support / terms / privacy / my / user），只按**最后一段**判定，避免误伤 `/s/dashboard-notes`。
- 新增 `_DOWNLOAD_PATH_RE`；`_strong_signal` 改为：必须命中 **token / 文件名 / 下载端点** 之一，通用页与社交域名一律 False。
- 结果：`/dashboard` 不再能“提取成功”，页面没有合格候选时按 `LINK_NOT_FOUND` 处理。

### F-R7-03 导出 direct_fetch（P1）

协议说「原样保留」，`export_eval.py` 实际只留在 checkpoint 里。

**改动（`scripts/export_eval.py`）**

- `build_rows` 带出 `_direct_fetch`（`detail.direct_fetch` 或 `result.direct_fetch`）；
- `write_outputs` 把它写进 `eval.json` 的 `sites[]`（有才写）；
- `level=L3-F` 但缺 `direct_fetch` → 计入 problems → exit 2、不落盘。

### F-R7-04 未执行 target / coverage（P1）

R7-A 停批后 9 站没跑，但 coverage 里仍沿用 R6 的 `L1`。

**改动**

- `scripts/export_eval.py`：`LEVELS` 新增 `NOT_EXECUTED`；`status ∈ pending/running/queued` → `level=NOT_EXECUTED`、`reason=NOT_EXECUTED`（优先于其它判据）。
- `scripts/check_coverage.py`：`coverage.csv` **按 seq 唯一**，复测取最近一批（R7 覆盖 R6）；`batch_rows` / `unique_seq` 两套计数照旧打印。

---

## 2. 测试（`training/tests/check_t21.py`，10 项，全本地）

| # | 用例 | 断言 |
| ---: | --- | --- |
| 1 | 入口条件 | 隐藏文件框 → `element_present`；`nav=45s` → 45s，`nav=8s` → 30s；导航步超时一致 |
| 2 | 可见输入框 | `element_present` 通过；`element_hidden` 超时（旧行为反例） |
| 3 | full 重观察 | `#old-submit` → `#go`；页面 change 事件 = **1**（没有二次选文件） |
| 4 | 关闭重观察 | 保持旧行为：`LOCATOR_NOT_FOUND`，不换控件 |
| 5 | 模式卡 | 「Send / Create code and share files」不进提交候选，选中 `#real` |
| 6 | 链接规则 | t.me/twitter → 社交；`/dashboard` `/home` `/account` `/login` → 通用页；`/s/AbC123` 仍成立 |
| 7 | 整页采集 | t.me 与 `/dashboard` 被排除，`/s/AbC123` 保留 |
| 8 | 导出 direct_fetch | `sites[].direct_fetch` 原样；L3-F 缺它 → exit 2 且不落盘 |
| 9 | 未执行 | `pending` / `running` → `NOT_EXECUTED`（level+reason） |
| 10 | 覆盖 | 同一 seq 后批覆盖前批；coverage 唯一 1 行 |

同时更新了受口径影响的旧用例：
`check_t13c`（coverage 唯一：明细 40 / 唯一 39）、`check_t16`（coverage 唯一 4 行）、
`check_t18`（隐藏文件框条件改 `element_present`）。

---

## 3. 门禁

```
SUITES 增加 t21；EXPECTED_TOTALS = {"tests": 253, "contracts": 12, "workflow_tests": 6}
acceptance：**253/253 + 12/12 + 6/6，28 阶段全 passed，exit 0，`product_release_approved=true`，`limitations=[]`**
（10m54s，28 阶段；证据 `training/output/workflow/20261209-220726-50019a77/workflow.json`）

三次 acceptance 的失败都在测试断言侧，没有改代码口径去迁就数字：
第一次 check_t13c / t16（coverage 唯一后行数变了）、t17（守卫文案被模式词误伤）、t18（`element_hidden` → `element_present`）；
第二次 check_t08（`/app/download` 先命中通用页、归因变了，调整排除顺序保留营销归因），
第三次全绿（253/253、12/12、6/6）。
```

文档同步：`README.md`、`training/README.md`、`training/WORKFLOW.md`、`docs/AGENT_PLAN.md`、
`skills/file-share-training/SKILL.md`（26 组 / 253 项）。

---

## 4. T21b：门禁确定性（2026-12-10）

`check_batch.case_selection_filters` 把 `last_verified_at` 写死成 `2026-12-03T10:00:00`，
而 `skip_recent_days=7`。到 2026-12-10 这条记录已是 7 天 1 小时前，用例从「应跳过」
变成「不跳过」，门禁随日历变红（实测：`recently_verified_service_ids(7)` 对
`2026-12-03` 返回 False，对「3 天前」返回 True）。

**改动（只改测试）**

```python
recent = (datetime.now() - timedelta(days=3)).isoformat(timespec="seconds")
conn.execute("UPDATE services SET last_verified_at=? WHERE service_id=?", (recent, sid))
```

全仓复查：`skip_recent` / `since_days` 的窗口比较只有两处——
`check_batch`（已改）与 `check_replay`（`since_days=7` 比的是测试运行中**刚创建**的
`runs.finished_at`，不会过期）。其余硬编码日期（`uploaded_at`、`updated_at`、
`generated_at`、`started_at`）都只是 fixture/展示/导出字段，没有任何与 `now` 的比较。
**业务代码未改。**

结果：`check_batch` 7/7；acceptance **253/253、12/12、6/6、28 阶段、exit 0、
release=true、limitations=[]**（`training/output/workflow/20261210-112053-08b569fe/workflow.json`）。

---

## 5. 已知边界（不在这轮修）

- **L3-F 的链接仍是人工还原的**（filexl 从 Telegram 分享按钮参数、kipmi 从分享码 + 页面 JS）。
  T21 只保证“工具不会再把这个当成功”，没有让工具自动找回真链接。
- 重观察只在 **full** 打开；`execute` 模式行为不变。
- 停止规则仍在批外（看门狗），本轮的 coverage 口径修正不改变这一点。
- 未重跑 R7：R7-A 的 14 行保持不变；重测并用新代码导出后再看 `L1 → L3-T` 的转化率。

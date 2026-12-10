# T22 修复记录（R7 补跑前）

**日期** 2026-12-10　**仓库** `E:\desk\爬虫\skill`　**基线 HEAD** `da12c3e`（T21 已提交；本轮改动在工作区，未提交）
**门禁** 253/253 → **263/263**（+10），独立契约 12/12、工作流自测 6/6
**验收** `training/output/workflow/20261210-132529-af4240c3/workflow.json`：29 阶段全 passed、exit 0、`product_release_approved=true`、`limitations=[]`，10m48s

---

## 触发

R7 重测（23 站，出口 HK）只跑到第 14 站就被停批：`SUBMIT_FORM_MISMATCH` 累计 3
（`securetransfer.fr` / `khamli.com` / `share2file.com`），另有 `wdfiles.ru` 入口
45s 超时、`--nav-timeout 45000` 导致首轮 23 站全部 `INVALID_PLAN`、`reobserve`
在证据里查不到、`eval.json` 的 `note` 永远为空。

---

## 1. F-R7-07：提交判据收成一份（`training/submit_policy.py`）

**根因不是「规划器没有表单判据」**——`_pick_submit` 从 T17 起就要求
「在 form 内且 `form_has_file>0`，否则 `near_file`」。问题是**三处各写一套**：

| 位置 | 旧判据 |
| --- | --- |
| 规划期 `_pick_submit` | `in_form` → `form_has_file>0`；否则 `control.extra["near_file"]`（`sbNearFile`：父/祖父节点里有文件框，容器语义） |
| 执行期 `_JS_SUBMIT_FORM` | 只算**几何**：`|top|<300 && |left|<600`，完全不看容器 |
| 重观察 `_submit_control_usable` | 复用执行期那套 |

于是「无 `<form>` + 竖向堆叠」的 SPA（CTA 在首屏下方）在规划期 `near_file=true`、
执行期 `near=false` → 必 `SUBMIT_FORM_MISMATCH`。

**改法**：

- 新增 `training/submit_policy.py`：`can_submit(has_form, form_has_file, near_file, near_geom)`
  与 `can_submit_control(control)`，阈值常量 `NEAR_TOP_PX=300` / `NEAR_LEFT_PX=600`；
- `browser.py`：`sbDescribe` 新增 `near_file_geom`（几何邻近，`position:fixed` 除外）；
  `Control.extra` 同步采回；
- `_JS_SUBMIT_FORM`：无 form 时同时返回 `near_file`（容器，与 `sbNearFile` 同逻辑）
  和 `near_geom`（几何），执行期 `_submit_form_ok` 直接调 `can_submit`；
- `_pick_submit` / `_pick_start_button` / `_reobserve_submit` 全部走同一函数；
- 不满足 → 不选 submit，`submit_strategy=none`，`details.submit_rejected` 记
  `FORM_MISMATCH_RISK`（表单里 0 文件框 → `FORM_HAS_NO_FILE`），
  另附 `submit_rejected_controls`（前 3 条 selector + 原因）；
- 选后才出现的探索候选同样要过 `can_submit`。

**与「启动按钮」的优先级**：`can_submit` 拒绝掉的只是**提交**候选；若页面另有能过同一判据的「启动传输」按钮（`_pick_start_button`），策略落 `click_start`，`submit_rejected` 同时留痕（说明「提交候选被拒、改用启动按钮」）。两者都没有才是 `submit_strategy=none`。

**方向性验证**：`/boxed.html`（容器里有文件框，按钮隔 800px）——旧执行期只看几何会拒，
现在规划与护栏都放行；`/far.html`（无 form + 700px）——规划即 `none`，不再产出必被拒的点击。

## 2. F-R7-09：文件框入口条件一律 `element_present`

`_entry_condition` 此前先找「可见文件框」→ `element_visible`。`wdfiles.ru` 的
`#add_files_btn` 被自定义按钮盖住，快照判可见、运行时不可见 → 45s 白等。

现在：**只要有文件框就用 `element_present`**（唯一性优先）；没有文件框才退回
`element_visible` / `url_matches` / `url_changed`。

## 3. F-R7-06：CLI 超时单位兜底

`--nav-timeout` / `--page-timeout` / `--link-timeout` / `--download-timeout` 默认是**秒**
（`type=float`，代码里 `×1000`）。协议 §8 又写着 `--nav-timeout 45000`，
按秒解释就是 12.5 小时 → plan 校验器判「单步/累计越界」，R7 重测首轮 23 站全废。

现在 `_normalize_timeout()`：**>600 按毫秒解释并 stderr 告警**（不静默、不 exit），
`_apply_timeouts()` 统一换算并把 `effective_nav_ms/page/link/download` 写进 `CONFIG` 与
批次 `options`，启动打印一行 `[超时] nav=…ms page=…ms …`。help 四行都标注了单位。

## 4. F-R7-08：`reobserve` 留痕

`_flush_execution` 的 payload 是白名单，`reobserve` 只在内存对象上；批次明细也没带。
现在 `execution.json` 带 `reobserve`（`from/to/reason/ok`），`_detail_from_upload`
把它并进批次 `detail`（空记录不写 key）。`_detail_from_upload` 同时提成模块级函数（纯函数），便于单测。

## 5. F-R7-10：`detail.note` 进 eval.json

`note` 此前只拼 3 个标记（`evidence_missing` / `shadow_possible` / `entry_unobserved`），
`detail.note` 永远看不到。现在把 `detail.note` 放在最前，用 `；` 连接；没有时是空串，
**字段始终存在**。

---

## 测试（`training/tests/check_t22.py`，10 项，全本地 fixture）

1. `can_submit` 与执行期 `_submit_form_ok` 对 5 组输入结论一致（含「表单里 0 文件框」拒绝）；
2. 无 form + 700px 远 → `submit_strategy=none` + `submit_rejected=FORM_MISMATCH_RISK`，不产出点击；
3. 无 form + 紧邻 → 仍规划 submit，不留 `submit_rejected`；
4. 表单里 0 文件框（非联系类，避免被 T17 先排掉）→ `FORM_HAS_NO_FILE`，`_pick_submit=None`；
5. 隐藏文件框 → 入口条件 `element_present(#pick)`，且该条件 2s 内在隐藏 input 上通过；
6. 容器近 + 800px 几何远 → 规划 submit **且**护栏放行（旧执行期必拒）；
7. 超时：45000/25000 → 45000/25000ms + 告警；45/25 → 同样 ms 且不告警；help 四行含「秒」；
8. `reobserve` 写进 `execution.json`（`#old-submit → #go`），change 事件 = 1（没有二次选文件）；
9. `_detail_from_upload` 带出 `reobserve`（空记录不写 key）；
10. `eval.json`：`detail.note` 原样带出；无 note 时为空串且字段存在。

**门禁过程（如实记）**：第一次 acceptance 在 `check_planner` 失败两项——`case_simple` 是入口条件断言仍写 `element_visible`（规则变更，见下节）；`case_multistep` 是我把 `Candidate` 当 `Control` 传进去导致的真 bug（见「自查」）。两处修完第二次全绿。

## 改动的既有断言（1 条，规则变更不是放宽）

`training/tests/check_planner.py::case_simple` 原来断言入口条件是
`element_visible`；T22 起文件框一律 `element_present`，故改为 `element_present`，
并在用例里写明原因。**其它既有断言一条未改**：`check_t10/t15/t17/t18/t19/t21`
（含 `near_file` 语义、联系表单拒绝、护栏文案、重观察）全部原样通过。

## 自查中发现并修掉的自身缺陷

首版把「选后才出现」的探索候选误传成 `Candidate` 而不是 `Candidate.control`：
`can_submit_control` 用 `getattr(control, "extra", {})` 拿到空 dict，于是
`check_planner::case_multistep` 里那个按钮被一律判死、`appeared_after_select=false`。
两处都修了：调用点改传 `.control`，`can_submit_control` 也加了防御性解包
（传入 `Candidate` 时自动取 `.control`），并写了注释说明来由。

## 边界（本轮没做的）
- `enviarchivos` 的 `#btn-send` 不可见、`sealfile/filesharefast` 的选择器执行期消失、
  `realtimesender` 按钮常 disabled —— 这三类仍记 TOOL，不在本轮范围。
- 几何邻近仍是固定阈值（300/600px），没有做滚动/视口外判定；CTA 在首屏下但同容器时靠
  `near_file` 兜住，跨容器且超阈值仍会被拒（现在**规划期就拒**，不会再变成执行期停批）。
- `--nav-timeout` 的「>600 按毫秒」是**兜底**，不改变「默认秒」这一事实；新脚本建议直接写秒。

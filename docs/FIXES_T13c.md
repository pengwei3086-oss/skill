# T13c：行号口径统一（序号）、跨批覆盖对账、rgpd 同意按钮（批 3 前）

**日期** 2026-12-08　**基线** `bd231b0`（T13b 已提交）　**改动** 11 改 3 新，全部留在工作区
**触发** R6 批 2 收口时暴露的三件事：①`eval.csv` 的 `row` 是 xlsx 物理行号，比台账序号大 1，切片文件还会重编号；②两批之间没人对账，重叠/缺口靠人肉；③`largefile.com` 的提交步骤点在 `#rgpd_ok_btn`（GDPR 同意按钮）上。

---

## 1. 改了什么

| # | 问题 | 处置 | 文件 |
| --- | --- | --- | --- |
| 1 | `row` 语义含混（物理行号 vs 台账序号） | CSV 的 `row` 改成**台账序号** = `source_row - 1`；JSON 每站**同时保留 `source_row`**；`--expect-rows 156` 时额外断言序号连续 1..156；缺 `source_row`（<2）直接 exit 2 | `scripts/export_eval.py` |
| 2 | 跨批没有覆盖对账 | 新增 `check_coverage.py`：多份 `eval.csv`/目录 → `coverage.csv`（`seq,url,batch,level`）；缺口 exit 3、同 `seq` 不同 URL exit 3、同 `seq` 同 URL 只列「复测」 | `scripts/check_coverage.py`（新） |
| 3 | GDPR 同意按钮被当提交 | `sbInDialog` 正则与 `cookieWords` 补 `rgpd`/`consentement`；`_CONSENT_WORDS` 补 `rgpd`；新增 `_consent_text()`/`_is_consent()`，把 `id`/`name` 纳入比对 | `training/browser.py`、`training/analyzer.py` |
| 4 | 没有回归 | T13 补 1 项（全量序号断言）、T10 补 1 项（rgpd 三处：JS 识别 / id 兜底 / 计划无点击）、新增 T13c 6 项 | `training/tests/check_t13.py`、`check_t10.py`、`check_t13c.py`（新） |

分母：`198 → 206`（T10 6→7、T13 12→13、T13c 新增 6）。同步 `workflow.py`、README、training/README、WORKFLOW、AGENT_PLAN、SKILL.md 六处。

---

## 2. 为什么 `row` 要改成序号

清单是 xlsx，**第 1 行是表头**，所以 `source_row = 台账序号 + 1` 恒成立：

```
序号 1..20  ←→ source_row 2..21   （R6 批 1）
序号 20..39 ←→ source_row 21..40  （R6 批 2，按用户裁决取「严格 row=21–40」，与批 1 在序号 20 重叠）
```

旧口径下游会遇到两个坑：

1. **整体错位**：拿物理行号当序号，156 行汇总的第一行就是 2，最后一行 157，跟台账对不上；
2. **切片重编号**：把清单切一半存成 `rows21_40.xlsx` 再喂 loader，切片的第一条数据行重新编号成 2，序号直接变成 1..20，与批 1 撞车。

改法只动导出层，不动 loader/checkpoint：`batch_checkpoint.json` 保留物理行号（那是"文件第几行"的事实），`eval.csv` 给序号（那是"台账第几站"的口径），JSON 两列都有，谁都能回查。

配套断言：`--expect-rows 156` 时校验 `seqs == [1..156]`，缺号/重复分别打印。**只校验行数是不够的**——156 行但序号 2..157 一样是错的。

---

## 3. 覆盖对账的三种结论

| 形态 | 判定 | 退出码 |
| --- | --- | --- |
| 1..20 + 21..40 | 连续无缺口 | 0，提示"下一批从 41 起" |
| 1..20 + 20..39（R6 真实形态） | 连续，seq 20 标「复测」（同一 URL） | 0，提示"下一批从 40 起" |
| 1..20 + 22..40 | 缺 seq 21 | 3 |
| 同一 seq 指向不同 URL | 行号错位（不是复测） | 3 |

R6 实测（两批真实数据）：

```
[完成] 40 行 / 2 批 → r6/coverage.csv
[批次] batch_20261208-145919_f9ad、batch_20261208-183418_1526
[覆盖] 序号 1..39；缺号 0 个 []
[重复] seq 20（复测）：… → ['https://freefilesshares.com']
[下一步] 下一批从 seq 40 起（当前已连续覆盖 1..39）
```

---

## 4. rgpd：为什么光加词还不够

R6 批 2 的 `largefile.com`：提交控件 `#rgpd_ok_btn`，文案「Continue」。三处都躲过了旧规则：

| 旧规则 | 为什么没拦住 |
| --- | --- |
| `<dialog>` / `role=dialog` | 横幅是普通 `<div id="rgpd_banner">` |
| `sbInDialog` 正则 `/cookie|consent|gdpr/` | 法语缩写是 `rgpd`，不匹配 |
| `_CONSENT_WORDS` 文案词 | 「Continue」不在词表里；`id` 根本没进比对范围 |

所以修法分两层：

1. **JS 侧**（根因）：`sbInDialog` 的 blob 里本来就带 `id`/`class`/`aria-label`，正则补 `rgpd` 后 `#rgpd_ok_btn` 直接判 `in_dialog=true`，两个 picker 都会跳过；
2. **Python 侧**（兜底）：`_is_consent()` 把 `id`/`name` 一起比对，哪怕 `in_dialog` 因为页面结构变化漏了，`rgpd_ok_btn` 这个名字照样能拦住。

`_pick_start_button` 同理——它的 haystack 之前只看文案/name，现在改用 `_is_consent`。

---

## 5. 测试

| 套件 | 项数 | 新增/改动 |
| --- | ---: | --- |
| `check_t13` | 12 → **13** | 基本导出断言 `row=1,2` + JSON `source_row=2,3`；新增"全量 156 → 序号 1..156；整体错位一格 → exit 3 且不落盘" |
| `check_t10` | 6 → **7** | `/rgpd-continue.html`：`in_dialog=True`（JS 认出来）、`id` 兜底（构造 `in_dialog=False` 的快照仍拒绝）、整条计划无点击、`submit_missing=NO_SUBMIT_CONTROL` |
| `check_t13c` | 新增 **6** | 相接通过 / 重叠只列复测 / 缺号 exit 3 / 同 seq 不同 URL exit 3 / 输入缺失 exit 2 / 目录输入递归 |

全部本地：临时目录造假 `eval.csv`、只连 `127.0.0.1` 的临时 HTTP 服务，不联网、不访问公网站点、不调模型。

---

## 6. 两批重导（口径切换的落地）

| 批次 | head | 序号 | 证据列 | counts |
| --- | --- | --- | --- | --- |
| 批 1 `batch_20261208-145919_f9ad` | `bd13fa4` | 1..20（原 2..21） | 20/20 不变（逐条比对一致） | `L1 18 / L0 1 / ENV 1` |
| 批 2 `batch_20261208-183418_1526` | `bd231b0` | 20..39（原 21..40） | 20/20 不变 | `L1 12 / L0 5 / ENV 3` |

重导只换序号口径：`level`/`reason`/`evidence`/`exit_ip` 一行没动，`eval.json.head` 各自保留。

---

## 7. 协议同步（私有包 `10_全量评估协议.md`）

| 段落 | 改动 |
| --- | --- |
| §1 | "换出口必须新开批次"保留；补"同 `loc` 不同 IP **可汇总**（按批分列出口），跨 `loc` 不合并" |
| §3 | `row` 口径改成台账序号（= `source_row - 1`）；JSON 示例带 `source_row` |
| §7 | 补序号口径说明、`--expect-rows 156` 的序号断言、`check_coverage.py` 用法与三种结论 |
| §8 | 出口行同步"同 `loc` 可汇总"；commit 行标注"T13c 改动仍在工作区，提交后改 hash" |
| §9 | 开批前必做：`curl` 取 `api.ipify.org`；上一批 `ENV` 站点单独 `curl -I` 复验（`uguu.se`、`sharelargefilesfree.com`） |

---

## 8. 未做

- **没有 commit / push**：改动全在工作区。提交后要把协议 §8 的 B4 改成本次提交的 hash（T13b 那次的漏改就是这么产生的）。
- **没有联网跑公网站点**：本轮的验证全部在本地样例页/临时数据上完成。
- **`uguu.se` / `sharelargefilesfree.com` 未复验**：按协议 §9 留到批 3 开批前用 `curl -x 7897` 做，属环境判定，不属于代码改动。
- **`check_coverage` 未在真实 156 行上跑过**：目前只有两批 39 个序号的真实数据；满 156 行后要再跑一次确认 `1..156` 无缺口。

---

## 9. 门禁

```bash
python -m training.workflow --mode acceptance --output-dir <私有>/t13c/acceptance
```

| 项 | 结果 |
| --- | --- |
| 自测 | **206/206**（`tests.actual = expected = 206`） |
| 独立契约 | **12/12** |
| 工作流自测 | **6/6** |
| 阶段 | **21 个全 passed**（19 组自测 + contracts + workflow-tests） |
| 退出码 / 发布 | `0` / `release=true`、`limitations=[]` |
| 耗时 | 9m46s |
| 证据 | `E://desk//爬虫//测试准备//t13c//acceptance//20261208-184855-985b0266//workflow.json` |

分组计数与预期一致：`check_t13` 13/13、`check_t13c` 6/6、`check_t10` 7/7（其余组项数未变）。

---

## 10. 文件清单（工作区，未提交）

| 文件 | 性质 | 内容 |
| --- | --- | --- |
| `scripts/export_eval.py` | 改 | `row = source_row - 1`、`FULL_ROWS` 序号断言、JSON 加 `source_row`、`source_row<2` 报错 |
| `scripts/check_coverage.py` | **新** | 多批 `eval.csv` → `coverage.csv`，缺口/冲突 exit 3 |
| `training/browser.py` | 改 | `sbInDialog` 正则 + `cookieWords` 补 `rgpd` / `consentement` |
| `training/analyzer.py` | 改 | `_CONSENT_WORDS` 补 `rgpd`；`_consent_text()` / `_is_consent()`（含 id/name）；两个 picker 改用 `_is_consent` |
| `training/tests/check_t13.py` | 改 | 序号断言（12 → 13 项） |
| `training/tests/check_t13c.py` | **新** | 覆盖对账 6 项 |
| `training/tests/check_t10.py` | 改 | rgpd 用例（6 → 7 项） |
| `training/workflow.py` | 改 | `SUITES` 加 `t13c`；`EXPECTED_TOTALS.tests` 198 → 206 |
| `README.md` / `training/README.md` / `training/WORKFLOW.md` / `docs/AGENT_PLAN.md` / `skills/file-share-training/SKILL.md` | 改 | 分母与套件数同步（206 / 19 组） |
| `docs/FIXES_T13c.md` | **新** | 本文 |

已安装 skill `~/.codex/skills/file-share-training` 已整体重新同步，4 个文件 sha256 与仓库一致（`t13c/skill_sync.json`）。

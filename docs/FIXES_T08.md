# T08 交付记录：分享链接误提取与 artifact 可用性（F-07-01 / F14）

**日期** 2026-12-07　**基线** HEAD `c416173`（工作区改动未提交）　**范围** 只修 F-07-01，不动其他问题
**证据来源** R2-2 首轮真实探索（`E:\desk\爬虫\测试准备\r2\R2-2_结果.md`）

## 1. 为什么修

R2-2 在 5 个 `planned` 站点上全部未能跑通，其中两站的失败直接指向取链：

| 站点 | 现象 | 复核 |
| --- | --- | --- |
| sharequik.com | `share_link_found=true`、`share_verified=false`，提取到 `https://sharequik.com/filemail-alternative` | 该 URL 是 SEO 页（标题含 `Filemail Alternative…`，`text/html`，90 KB） |
| swiftsend.io | 分享页校验判 `payment_required`，站点被判"需付费" | 提取到 `https://swiftsend.io/en/compare/filemail`，标题 `SwiftSend vs FileMail`，正文 `pricing` 出现 28 次——**营销对比页**被当分享页，付费判据来自营销页 |

后果有三层：① 站点级结论被带偏（把营销页当分享页 → 判付费）；② `artifacts` 表落下 `share_url` 指向营销页的记录；③ `latest_artifact`/`latest_training_artifact` 只按"`share_url` 非空"筛选，会把这种无效记录当成可用基线，回放挑选（`transfer --random`）也可能选中。

## 2. 复现（修复前）

```powershell
# 真实站（会真实上传，需授权与预算；这里仅记录当时的形态）
& $PY -m training.train --mode full --input $IN --url https://swiftsend.io --test-file $A --output-dir <隔离目录>
#   修复前：status=blocked / error_code=PAYMENT_REQUIRED，artifacts.share_url = https://swiftsend.io/en/compare/filemail

# 本地最小复现（不需要外网）
python -c "from training.executor import _exclusion_reason as e; print(e('https://x.test/en/compare/filemail','https://x.test/'))"
#   修复前：''（未被排除）
```

## 3. 改动

| 文件 | 改动 | 对应要求 |
| --- | --- | --- |
| `training/executor.py` | 新增 `_MARKETING_PATH_WORDS`（alternative/compare/vs/feature/use-case/solutions/integration/app）、`_is_marketing_path()`（按**路径分段**匹配：整段、`-word`、`word-`、`_word`、`word_`）、`_has_share_evidence()` | ③ |
| 同上 | `_exclusion_reason(url, entry_url, *, token="", filename="")` 增加营销页排除：营销路径且地址不含 token/文件名 → `"营销/对比类页面，不是分享页"` | ③ |
| 同上 | `_strong_signal()` 对营销路径直接返回 False（不再靠"最后一段像随机串"过关） | ③ |
| 同上 | `_score_candidate()` 对营销路径 −4 分（排序时自然靠后） | ③ |
| 同上 | `extract_share_links()` / `extract_share_link()` 调用点传入 `token`/`filename` | ③ |
| 同上 | `train_upload()`：`share_verified=false` 时 `share_url` 与 `file_url` 置空，候选 URL 写进 artifact `note`；观察记录（`upload_evidence`）保留原候选与校验结果作失败证据 | ① |
| `training/store.py` | `latest_artifact()` 增加 `storage_policy NOT IN ('requires_auth','captcha_required','payment_required')`，并把"只返回可用记录"写进 docstring（未校验记录因 `share_url` 为空天然被排除） | ② |
| `training/tests/check_t08.py` | 新增 6 项正反例（见 §4） | ④ |
| `training/workflow.py` | `SUITES` 增加 `t08`；`EXPECTED_TOTALS.tests` 154 → **160** | ⑤ |
| `README.md`、`training/README.md`、`training/WORKFLOW.md`、`docs/AGENT_PLAN.md`、`skills/file-share-training/SKILL.md` | 组数与分母同步（13 组/154 → 14 组/160），补 F-07-01 说明 | ⑤ |
| `docs/issues.json` | 新增 `F14`（`fixed_by: T08`） | ⑤ |

**没有改**：判定口径（`share_verified` 的定义）、`MIN_SHARE_SCORE` 阈值、`_EXCLUDE_PATH_WORDS` 既有词条、其他 F 编号问题。

## 4. 测试（6/6）

```powershell
python -m training.tests.check_t08      # [结果] 6/6 通过
python -m training.workflow --mode acceptance   # 160/160 + 12/12 + 6/6
```

| 用例 | 断言 |
| --- | --- |
| 营销路径直接排除 | `/en/compare/filemail`、`/filemail-alternative`、`/features/secure-transfer`、`/app/download` 全部返回营销页理由 |
| 带 token 不被误杀 | `https://x.test/compare/<token>/file` 不因营销规则被排除，且判为强候选 |
| 同页只选真链接 | 一页同时有两条营销链接 + 一条 `/s/AbC123xyz` → 只选出真链接，两条营销链接进 `rejected` |
| 营销页无强证据 | `/compare/filemail` 不是强候选；`/s/AbC123xyz` 仍通过（不一刀切） |
| 未校验记录不进 latest | `share_url=""` 的记录不参与 `latest_artifact` |
| 阻断记录不进 latest | `payment_required`/`captcha_required` 被跳过，`anonymous_hosted` 仍是 latest |

## 5. 门禁与分母

| 项 | 值 | 证据 |
| --- | --- | --- |
| 自测 | **160/160**（14 组，新增 `check_t08` 6 项） | `workflow.json → test_totals.tests.match=true` |
| 独立契约 | 12/12 | 同上 |
| 工作流自测 | 6/6 | 同上 |
| 阶段 | 16 个全部 passed，exit 0，`product_release_approved=true`，`limitations=[]` | `E:\desk\爬虫\测试准备\r2\acceptance\<run>\workflow.json` |

## 6. 没有做（明确边界）

1. **没有重跑真实站点**：本轮"不联网"，修复只由本地正反例与门禁证明；swiftsend 的"是否真的需要付费"仍未获得证据，报告里已撤回该结论。
2. **没有修 F-08-01 / F-08-02**（规划器把随机 id 当选择器、把 `h1>a` 当提交按钮）：这两个缺陷让 5 个 `planned` 站 0 通过，但不在本轮授权范围。
3. **没有加 `accepted` 列**：采用"`share_url` 置空 + note 留证"这一支，避免 DB 迁移；可用性判据集中在 `latest_artifact` 一处。
4. **没有动 `replay_candidates`**：它已有自己的 verified/近期条件，本轮只改 `latest_*`。

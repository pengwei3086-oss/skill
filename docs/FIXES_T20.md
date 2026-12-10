# T20：挑战页不再当 L0（R8 前）

**仓库** `E:\desk\爬虫\skill` @ `6f5729b`（T23 已提交；T20 在工作区，未提交）
**门禁** 275/275 → **281/281**（+6），独立契约 12/12、工作流自测 6/6\n**验收** `training/output/workflow/20261210-163946-54ffdfb5/workflow.json`：30 阶段全 passed、exit 0、`product_release_approved=true`、`limitations=[]`，10m48s

## 1. 问题

R6 批 7/8 三站被记成 `L0/NO_UPLOAD_ENTRY`：

| seq | 站 | 实际页面 |
| ---: | --- | --- |
| 138 | `up6.cc` | `Just a moment...`（replan_t18） |
| 142 | `veilshare.com` | `Just a moment...`（replan_t19） |
| 152 | `u.ua` | `Перевірка безпеки`（replan_t19） |

它们的页面没有文件框，`NO_UPLOAD_ENTRY` 判据就落 L0——等于把「站点用挑战页挡住采集」误读成「站点不支持上传」。之前 F-R6-23 一直挂着等口径，T20 定为 BLOCKED。

## 2. 改动（`scripts/export_eval.py`）

- 新增 `_challenge_page(item, result)`：只读 checkpoint / run_summary 已有字段，不联网；
  - title 命中 `just a moment` / `checking your browser` / `перевірка безпеки`（小写比对）；
  - 或 HTTP 403 且错误/正文带 Cloudflare 特征（`cloudflare` / `cf-ray` / `cf-browser-verification` / `attention required` / `ray id` / `__cf_chl_` 等）；
  - 单独 403 不算（可能是站点自己的鉴权），非 403 的 Cloudflare 字样也不算。
- `_derive_level`：挑战页判据放在 `BLOCKED_CODES` 之前、L0 之前 → `BLOCKED`；
- `_derive_reason`：显式 `detail.reason` 之后立刻判挑战页 → `CHALLENGE_PAGE`；
- `REASONS` 枚举加 `CHALLENGE_PAGE`，导出不再 exit 2；
- 显式 `detail.level` 仍优先（不覆盖人工结论）。

## 3. 重导与覆盖

批 7/8 的 checkpoint 里 `observation.title` 是空的——标题只存在于 replan_t18/t19 的 `run_summary.json`。所以重导时用 `--run-summary` 带对应证据：

| 批次 | 原 counts | 新 counts | 变化 |
| --- | --- | --- | --- |
| 批 7（20 行） | L1 17 / L0 3 | L1 17 / L0 2 / BLOCKED 1 | seq138 up6.cc → BLOCKED |
| 批 8（17 行） | L1 11 / L0 6 | L1 11 / L0 4 / BLOCKED 2 | seq142 / seq152 → BLOCKED |

`coverage_final.csv` 重导后 156 唯一、序号 1..156 连续、缺号 0；
`unique_seq` 计数 `BLOCKED 4→7`、`L0 36→33`，正好三站，其它等级不变。
证据：`r7/export_t20_batch07.log`、`r7/export_t20_batch08.log`、`r7/coverage_t20_final.log`。

## 4. 测试（`check_t20`，6 项，全本地 fixture）

三条 title（含大小写变体与乌克兰语）；403+Cloudflare / cf-ray 命中而单独 403、非 403 的 Cloudflare 字样不命中；真 L0 与普通上传页 title 不受影响；显式 `detail.level` 优先；导出映射 `BLOCKED/CHALLENGE_PAGE` 且 `counts` 正确；`run_summary.observation.title` 作为证据重导成立（批 7/8 的真实路径）。

## 5. 边界（本轮没做的）

- 不联网抓页面、不重新规划站点——只读 checkpoint / run_summary 里已有字段；
- HTTP 403 但没有任何 Cloudflare 特征仍是 L0/TOOL（保守，不猜）；
- R7 收尾 F1 的结果未变（那批没有挑战页标题证据）；报告 `R7_final_结果.md` 的覆盖数字已同步。

# Step9 测试矩阵与前置 fixture（准备稿）

> 状态：**Step9 本体尚未实现**。本文件只定义验收口径与已就绪的样例站点能力，
> 不把未实现的能力写成可用功能。fixture 已实现并有自测：
> `python -m training.tests.check_step9_fixtures`（6/6）。
>
> 依赖：Step2（契约/存储）与 Step6（下载校验）。Step9 需要新增
> `check_due_retention(now)`、保存期限解析、到期判定与证据记录，均不在本次范围。

## 1. 样例站点新增能力（`tests/upload_server.py`，纯增量）

| 能力 | 用法 | 行为 | 现有自测 |
| --- | --- | --- | --- |
| 有效期 | `/s/<id>?ttl=N` | 首次访问起算；N 秒后分享页与 `/d/`、`/dl/` 一律 410 | `ttl 到期` / `ttl 未到期` |
| 暂态失败 | `/d/<id>?fail=once` | 第一次 503，第二次 200 且字节不变；`failed_once` 可查 | `fail=once：首次 503 后恢复` |
| 状态查询 | `/status/<id>` | JSON 只读：`expired` / `remaining_seconds` / `downloads` / `consumed`，**不消耗**一次性链接 | `status 只读` / `未知 id` |
| 短有效期样例 | `?ttl=2` | 2–3 秒窗口，够 `check_due_retention(now)` 注入 now 做判定 | 同上 |
| 一次性链接（既有） | `?one=1` | 下载一次后 410 | `status 只读` 用例覆盖 |
| 密码链接（既有） | `/s/<id>?password=1` | 分享页要求输入密码 | Step6 自测已覆盖 |

`/status/<id>` 返回示例：

```json
{"exists": true, "id": "ab12cd34ef", "filename": "probe.txt", "size": 17,
 "consumed": false, "one_time": false, "failed_once": false, "downloads": 0,
 "ttl_seconds": 2.0, "remaining_seconds": 1.42, "expired": false}
```

设计约束：TTL 只在**首次带 `?ttl=` 的访问**时设定，后续访问不会续期；
未带 `?ttl=` 的链接永不过期（`remaining_seconds=null`），避免把「站点没写期限」
误判成「已过期」。

## 2. 验收矩阵（每条都要正反例）

| 条款 | 正例 | 反例 | 期望 |
| --- | --- | --- | --- |
| R1 元信息来源 | 清单里已有 IP/国家 → 直接采用并记 `geo_source=checklist`；DNS 能解析 → `geo_source=dns`，同时记 `geo_collected_at` | 两者都没有 → 保留 `unknown`，**不得**用域名猜国家/城市 | 每条记录都有 `geo_source` 与 `geo_collected_at`；未知保持未知 |
| R2 CDN/代理 | 解析到 CDN 地址（样例：`cdn.fixture.test` → 边缘节点 IP） | 站点真实源站不可见 | 只能写「当前解析地址的估计位置」，标注 `geo_scope=resolved_address`，不得写成源站位置 |
| R3 声明保存时间 | 页面文案含「保存 7 天 / expires in 7 days」→ 解析出 `retention_seconds`；设置页可选期限、下载次数、一次性 | 文案含糊（「长期保存」）或没有 → `retention_state=unknown` | 存**原文 + 来源 URL + 采集时间 + 解析值**，并区分站点默认 / 用户选择 / 无法确认 |
| R4 到期检查 | `check_due_retention(now)` 领取已到期项；同一 `now` 重复调用结果一致（幂等领取） | 用真实时钟 `sleep` 等待，或重复调用重复处理同一项 | 不 sleep、`now` 可注入、可重复调用；领取后状态可区分「已领取/待处理」 |
| R5 到期判定 | 短 TTL（`?ttl=2`）过期 → 记 `first_confirmed_unavailable_at` | `?fail=once` 首次 503 → 判「不确定」，**不算过期**；403/密码页也不等于过期 | 只有确定性不可用（404/410 且非暂态）才写 `first_confirmed_unavailable_at`；暂态只记「未确认」 |
| R6 证据 | 每次判定记录：方法（HTTP 状态/文案解析/哈希）、时间、证据路径 | 只有结论没有方法或证据 | 证据可回溯；时间用区间或「至少保存至」，不写精确过期时刻 |

## 3. Step9 实现时需要补的东西（未做）

- 存储：`services.geo_source/geo_collected_at`、`retention` 表（原文、来源 URL、采集时间、
  解析值、`retention_state`、`first_confirmed_unavailable_at`）、判定证据目录。
- 接口：`check_due_retention(now)`（可注入时间、幂等领取）、`parse_retention(text)`、
  `confirm_unavailable(...)`。
- 动作：到期复查复用 Step6 的下载/链接核验，不重新上传；命中 503 要走「暂态」分支而不是「过期」。

## 4. 与 Step8 修复的关系

Step8 的三个未达标项（full 批次统计维度、日志脱敏边界、摘要 run 字段）已在本轮修复。
`check_step9_fixtures` 与 `check_contract_examples` 是新增独立文件，不改既有断言，
**暂未并入 `workflow.py` 的 `SUITES`**：默认门禁仍是 13 组 154 项（原 152 + 本次 2）。
若要并入，需同步 `EXPECTED_TOTALS.tests` 与 README/training README/WORKFLOW/SKILL/references 五处数字。

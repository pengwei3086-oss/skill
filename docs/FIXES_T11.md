# T11 交付记录：分享页失败归因 + 登录模态阻断（F-08-09 / F-08-11）

**日期** 2026-12-07　**基线** HEAD `74df192`（T10 已提交）　**范围** 分享页探测归因、执行期阻断判定、run_summary 字段
**证据来源** R4 复测（`E:\desk\爬虫\测试准备\r4\R4_结果.md`）：uploadf 被误判、comfyfile 分类错误

## 1. 两个缺陷的现场

| 编号 | 站点 | 现象 | 根因 |
| --- | --- | --- | --- |
| F-08-11 | uploadf.com | 上传成功、取到 `/s/<token>.txt`，分享页探测返回 `HTTP 0，可达=False` → `SHARE_LINK_NOT_VERIFIED`（判成站点不可用） | `verify_share_link` 把「没有响应」与「链接失效」合并处理，且不重试 |
| F-08-09 | comfyfile.com | 选完文件弹 "Sign In to Upload"，执行器仍按计划点 `#upload-form > … > button`，等不到元素 → `TIMEOUT`（failed） | 执行器只看步骤结果，不看页面是否已经进入登录/注册流程 |

两者都不是「站点适配」问题，而是**归因**问题：一个把环境抖动算到站点头上，一个把 blocked 写成 failed。

## 2. 改动

| 文件 | 改动 |
| --- | --- |
| `training/executor.py` | `verify_share_link` 拆成两段：`_probe_share_once`（单次探测，原逻辑不变）+ `verify_share_link`（重试与归因）。HTTP 0 / 超时 / 连接错误 → 按 **2 倍超时重试一次**；仍失败置 `env_flaky=True`、`link_state="env_anomaly"`；4xx/5xx → `link_state="dead"`；200 且有 token/文件名/下载入口 → `"ok"`；否则 `"unverified"`。新增字段 `attempts`、`env_flaky`、`link_state` |
| 同上 | `train_upload` 新增 `result["share_probe"]`（url / http_status / reachable / attempts / env_flaky / link_state / filename_found / token_found / download_entry_found / error / checked_at），并按 `link_state` 分流：`env_anomaly` → `ENV_FLAKY`（不判死，候选链接只进 note 不进 `share_url`）；`dead` → `SHARE_LINK_DEAD`；其余 → 原 `SHARE_LINK_NOT_VERIFIED` |
| 同上 | 新增 `_JS_LOGIN_MODAL` + `detect_login_modal()`：只认「可见密码框」与「可见对话框（`[role=dialog]`/`<dialog>`/`[role=alertdialog]`）里的 Sign in / Log in / Create Account / register / 登录 / 注册 等文案」；导航栏 `<a>Sign in</a>` 不算模态 |
| 同上 | `execute_sequence` 在**每步动作前后**各查一次（`_guard_login_modal`），命中即抛 `AUTH_REQUIRED` 并截图 `login-modal-step<N>.png`；`ExecutionResult` 新增 `login_modal` 字段 |
| 同上 | `train_upload` 把执行期 `AUTH_REQUIRED` 映射为 **blocked**（`storage_policy=requires_auth`、artifact 备注「登录/注册模态阻断（未继续点击）」），不再混进 failed |
| `training/train.py` | 批次 item detail 追加 `share_probe` 与 `login_modal`（与 run_summary 同源） |
| `training/tests/check_t11.py` | 新增 9 项正反例 |
| `training/workflow.py` | `SUITES` 加 `t11`；`EXPECTED_TOTALS.tests` 172 → **181** |
| `README.md`、`training/README.md`、`training/WORKFLOW.md`、`docs/AGENT_PLAN.md`、`skills/file-share-training/SKILL.md` | 组数 16 → 17、分母 172 → 181 |
| `docs/issues.json` | 新增 F21（F-08-09，fixed）、F22（F-08-11，fixed）、F23（F-08-07，open）、F24（F-08-10，open） |
| `training/README.md` §14 | 修两处旧说明（见 §4） |

### 为什么「不判死」但也不写进 `share_url`

T08 定了条硬规则：**未通过校验的链接不写 `artifacts.share_url`**，否则 `latest_*` 与回放挑选会捡到营销页。
环境异常时链接其实可能可用，但这轮没有证据，所以：

- `share_url` 仍置空（不污染挑选）；
- 候选链接保留在 `artifact.note` 与 `share_probe.url` 里（可复核、可重试）；
- 结论写 `ENV_FLAKY` 而不是 `SHARE_LINK_NOT_VERIFIED`，报表上不会算成「站点不支持」。

## 3. 测试

`python -m training.tests.check_t11` → **9/9 通过**（83s）：

| 用例 | 断言 |
| --- | --- |
| 分享页 404 → 失效 | `status=404`、`link_state=dead`、`attempts=1`、`env_flaky=False` |
| 分享页 500 → 失效 | `status=500`、`link_state=dead` |
| 200 + 文件名 → ok | `filename_found=True`、`link_state=ok` |
| 200 无内容 → unverified | `link_state=unverified`（错误码仍是 `SHARE_LINK_NOT_VERIFIED`） |
| 无响应 → 重试 | 服务端只接连接不回包，`timeout=400ms` → `status=0`、**`attempts=2`**、`env_flaky=True`、`link_state=env_anomaly`，总耗时 5.5s |
| 点击后弹登录模态 | 停在 click 步、`error_code=AUTH_REQUIRED`、`login_modal.hits` 非空、**后续 `extract_link` 未执行**、`login-modal-step3.png` 存在 |
| 页面有可见密码框 | 第 1 步（navigate）之后即 `AUTH_REQUIRED`，`hits[0].kind=password_input` |
| 只有导航栏 Sign in | 不误报、`login_modal` 为空、流程 `ok` |
| `train_upload` 判 blocked | `status=blocked`、`error_code=AUTH_REQUIRED`、`storage_policy=requires_auth`、`login_modal.found=True` |

回归：`check_executor`、`check_downloader`、`check_planner` 20/20、`check_t04` 14/14、`check_t05` 7/7、`check_t06` 21/21、`check_t08` 6/6、`check_t09` 6/6、`check_t10` 6/6 全部 exit 0。

**门禁**：`python -m training.workflow --mode acceptance` → **181/181 + 12/12 + 6/6**，19 阶段全 passed，exit 0、`release=true`、`limitations=[]`，耗时 10m46s
（证据 `E:\desk\爬虫\测试准备\t12\acceptance\20261207-235449-5c06ab75\workflow.json`，`test_totals` 三项 `match: true`，`check_t11` 9 passed / 0 failed）。

## 4. 顺带修正的两处旧说明（`training/README.md` §14）

| 原文（旧） | 现状 | 改成 |
| --- | --- | --- |
| 「模型只参与 `--mode plan`；`execute`/`full`/`download`/重训都不传 `llm_call`」 | T05 起 full/execute/download/重训共用 `analyzer.Planner`，有 key 即调用，无 key 降级 | 改为「模型只在有 key 时才参与规划」，并写清 `replay` 永不调用模型 |
| 「`full` 不接受 `--plan`，要哈希校验就用 `--mode download --artifact-id` 补一步」 | `execute` 与 `full` 都接受已校验的 `--plan <json>` | 改为「`full` 一次跑完上传+下载+哈希」 |
| 「`save_to` 仍可指向任意路径」（同节另一条） | 规划校验已限制只允许 `DOWNLOAD_DIR` | 改为「`save_to` 只允许 `DOWNLOAD_DIR`」 |

## 5. 未做 / 边界

- **没有真实站点复测**：本轮不联网。uploadf 在新逻辑下应判 `env_anomaly` 而不是 `not_verified`，comfyfile 应判 blocked——都需要下一轮实测确认。
- **模态检测只覆盖 DOM 里的密码框与对话框**：Shadow DOM 内、iframe 内、纯 canvas 画出来的登录框检测不到（`page_signals` 已有 iframe 支持，但模态检测没走 frame）。
- **只重试一次**：网络抖动连续两次时仍判 `ENV_FLAKY`，不会再试第三次；这是有意的上界。
- `ENV_FLAKY` 是新错误码，报表侧若要按「站点不可用」统计，需要显式排除它（否则会把环境问题算进站点失败率）。

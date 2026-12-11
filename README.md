# 文件分享训练 Skill 与工作流

这个仓库封装临时文件分享网站的流程探索、上传下载训练、SHA-256 文件校验、操作次序表回放和验收汇总，供其他 agent 接手维护和调用。这里的“训练”是形成可复用的网站操作序列，不是模型微调。

**当前状态：核心链路可运行，验收默认门禁 30 组自测 293/293、独立契约 12/12、工作流自测 6/6 通过。** 2026-12-04 的基线为原有自测 89/89、工作流自测 6/6、独立契约 2/12；2026-12-05 完成 T01–T05（F01–F11）后独立契约全部通过，T07 把 T01–T05 正反例 42 项并入默认门禁（89 + 42 = 131），T06 又补 21 项并发/文件边界测试，本次再补 2 项（脱敏边界形态、full 批次统计维度），分母为 **154 项**；实际计数写入 `workflow.json` 的 `test_totals` 并与发布分母核对。**F12、F13 已在 T06 修复：单站调用改为任务局部计数（并发不串账、与全局对账）、真实双浏览器并发 + SQLite 同写、硬中断保留已完成项、HTML 只读头部、直链下载按 Content-Length 早拒并分块落盘。**仍不宣称大文件能力：默认上限 64MB，只按小探针实测。**F-07-01（R2-2 实测发现）已在 T08 修复：营销/对比页（`/compare`、`-alternative` 等）不再被当成分享页；未通过分享页校验的候选链接不写入 `artifacts.share_url`（只留 note/观察记录）；`latest_*` 只返回可用记录。T08 补 6 项正反例，分母 154 → 160。** **F-08-01/F-08-02（R2-2 实测发现）已在 T09 修复：随机生成的 id（`html5_*`、`:r*`、纯哈希/长随机串）不再被选成 selector，改用 name / aria-label / type / placeholder / nth-of-type，并在规划期做「当前唯一 + 二次加载一致」校验；提交与入口控件不再接受页头/导航/标题里的 `<a>`，找不到可靠提交按钮时按「选择即上传」并标 `NO_SUBMIT_CONTROL`。T09 补 6 项正反例，分母 160 → 166。** **F-08-03/04/05/06（R3 实测发现）已在 T10 修复：选完文件还要再点一次「Poursuivre / Начать загрузку」的站点，现在会在 `upload_file` 之后补一步有界的启动点击（文案命中 start/send/upload/poursuivre/начать… 才点，排除 consent/agree/cookie/gdpr 类按钮与对话框内按钮）；点了仍取不到链接照旧判 `LINK_NOT_FOUND`。`submit_missing`/`submit_strategy`/`selector_stability`/`nav_retry` 写进 `run_summary.json` 的 `planning` 段与批次 item detail，批量结果不用再从步骤表反推。导航超时/网络错误按 3 倍超时换页重试一次（默认 12s 不变），`nav_retry=true` 可追溯。T10 补 6 项正反例，分母 166 → 172。** **F-08-09/F-08-11（R4 实测发现）已在 T11 修复：分享页探测失败按三类归因——4xx/5xx 判 `SHARE_LINK_DEAD`，HTTP 0/超时/连接错误先按 2 倍超时重试一次、仍失败记 `ENV_FLAKY`（`env_flaky=true`，不判站点死，候选链接留证），200 但看不到文件名/入口仍是 `SHARE_LINK_NOT_VERIFIED`；结论写入 `run_summary.results[].share_probe`。上传流程每一步前后检测登录/注册模态（可见密码框，或可见对话框里的 Sign in / Create Account 文案），命中即停在当步、判 `AUTH_REQUIRED`（blocked 而非 failed）、截图留证，不再继续点击。T11 补 9 项正反例，分母 172 → 181。** **T13（R6 前整改）把分享页失败再分细一档：404/410 判 `SHARE_LINK_DEAD`；429 与 5xx 归 `env_anomaly`（重试一次、`env_flaky`，不判站点死）；403 落 `unverified`（按页面证据，不直接判死）。单站分享页探测总预算 ≤120s（含重试），超预算记 `budget_exhausted` 并落 ENV，`run_summary` 带 `probe_elapsed`；批次检查点开始记录实际 HEAD。新增 `scripts/export_eval.py`（eval.csv / eval.json，固定列序、UTF-8 无 BOM、reason 枚举校验、行数断言 156）与 `check_t13`。T13 补 8 项、T11 扩到 14 项，分母 181 → 194。** **T13b（R6 批次 2 前）补两处可观测性：导出证据路径三级回退（run_summary → `plans/<domain>_upload_v1.json` → 批次目录，都取不到才留空并在 JSON 标 `evidence_missing=true`，绝不写绝对路径）；`selector_stability` 里 `after == -1`（查询失败，不是 0 命中）单列 `probe_error`，不再算不稳定。T13 扩到 12 项，分母 194 → 198。** **T13c（批 3 前）统一了口径三处：①`eval.csv` 的 `row` 改成**台账序号**（= `source_row - 1`，xlsx 第 1 行是表头），JSON 同时保留 `source_row`；全量 156 行时额外断言序号连续 1..156——行数对、序号错位正是切片文件留到下游的坑。②新增 `scripts/check_coverage.py`：多批 `eval.csv` → `coverage.csv`（`seq,url,batch,level`），缺口 exit 3、同 `seq` 不同 URL exit 3、同 `seq` 同 URL 只列「复测」。③`sbInDialog` 的同意正则与 `_CONSENT_WORDS` 补法语 `rgpd`，`_is_consent` 把 `id`/`name` 一起比对：`#rgpd_ok_btn`＋「Continue」这种只靠 id 才认得出的 GDPR 按钮不再进 submit/start（R6 批 2 的 `largefile.com` 就是这么点错的）。T10 6 → 7 项、T13 12 → 13 项、新增 T13c 6 项，分母 198 → 206。** **T14（批 4 前）修两处误判：①提交/启动候选排除「菜单/更多操作/模式开关」——`sbDescribe` 新采 `role`/`aria-haspopup`/`aria-expanded`/`aria-pressed`，`_is_menu_like()` 命中菜单词（menu/options/more/actions/mode/encrypted/settings/manage）或菜单/开关语义即不选，`file.kiwi` 的 `#upload-more-trigger`「More upload actions」、`fileshot.io` 的 `#modeUpload`「Encrypted Upload」不再被当提交，真 `Upload`/`Send`/`Start` 照旧选中；②frame 读不到不再算「站点没入口」——plan 阶段捕获 `FRAME_EVALUATE_FAILED`/「无法读取」→ `skip_reason`/`error_code = TOOL_FRAME_ERROR`，导出落 `TOOL`，只有**纯净**的 `NO_UPLOAD_ENTRY` 才落 `L0`（老数据按 error 文案回溯判定）。新增 T14 6 项，分母 206 → 212。** **T15（批 5 前）修两处：①「返回/上一步」不再当提交——`_is_back_like()` 用**词边界**匹配 back / return / previous / prev，外加箭头字符（←/→），`filetransferx.com` 的 `#send-pick-back`「← Back」不再被写成「提交上传」，`Preview` 也不会被 `prev` 子串误伤；同时 `upload_trigger` 不能**单独**当提交——必须是真 button 语义（tag 限 button/input）且不带会跳转的 href，`<a role=button href=/upload>` 被拦。②读不到 DOM 统一记 TOOL——`CLOSED_SHADOW_ROOT_POSSIBLE` / closed shadow root / 跨域与 frame 一样落 `TOOL_DOM_UNREADABLE`（frame 仍记 `TOOL_FRAME_ERROR`），导出按 error 文案回溯兼容旧 checkpoint，只有**纯净**的 `NO_UPLOAD_ENTRY` 才落 `L0`（R6 批 4 的 `fromsmash.com` 由 L0 改判 TOOL，批 4 变成 16 L1 / 3 L0 / 1 TOOL）。新增 T15 6 项，分母 212 → 218。** **T16（批 6 前）纠正三处口径：①`CLOSED_SHADOW_ROOT_POSSIBLE` 不再是 `TOOL` 证据——它只是「没文件框 + 有自定义元素」的猜测（`next-route-announcer` / `astro-island` 这类框架元素也会触发），站点按纯净 `NO_UPLOAD_ENTRY` 落 `L0`，猜测只进 `note` 的 `shadow_possible=true`；`TOOL_DOM_UNREADABLE` 从此只用于**真实**读取失败（跨域 `SecurityError` / `SHADOW_READ_FAILED`），frame 失败仍需 frame 语境（`FRAME_EVALUATE_FAILED` / `FILE_INPUT_NOT_COLLECTED`），不能只凭「无法读取」四个字。②submit 排除邮件渠道（`Invia via email` / email / mail / courriel / 邮件），`purpurritransfer.com` 不再点它，计划保持「选择即上传」并把渠道写进 `note`。③`check_coverage` 输出 `batch_rows` 与 `unique_seq` 两套计数，对外只用 unique。新增 T16 6 项，分母 218 → 224。** **T17（批 7 前）修提交控件的表单归属：根因是规划器只判断"在表单里"，没判断"哪个表单"——`secureeu.eu` 的 `#contactSubmit`「Send Message」、`styloshare.com`「Send Feedback」都是真 submit，却提交的是联系/反馈内容。现在 `sbDescribe` 采 `form_has_file`/`form_id`/`form_action`，`_pick_submit` 要求「form 内有文件框」或「无 form 但紧邻文件框」，并排除 contact/feedback/message/subscribe/newsletter/login/register/support/report 类文案；守卫文案（`Select a file first`）不拒绝但改取 aria-label/value 并标 `label_is_guard`。执行期加 R7 护栏：点击提交前复核表单归属，不满足抛 `SUBMIT_FORM_MISMATCH`、停站不点、不重试（落 TOOL）。新增 T17 6 项，分母 224 → 230。** **T18（批 8 前）修三处：①「Add files / Choose files」这类文件选择器不再当提交——`_is_file_picker` 改看 `text+aria_label+label+name+id` 合并串，`transfernode.link` 的 `#pick-btn`（`aria-label="Add files"`、文案 `+`）不再被选，真提交 `#send-btn`「Launch transfer」进计划并记 `submit_disabled_at_plan=true`；②disabled 提交的就绪门——执行器点前最多等 3s 让它启用，仍禁用则抛 `SUBMIT_CONTROL_DISABLED`（停站、判 TOOL、不重试）；③隐藏文件框照常可用——`PageSnapshot` 新增 `file_inputs_total` / `file_inputs_visible`，`set_input_files` 对 `hidden` 框同样有效，导航条件改用 `element_hidden`，`NO_UPLOAD_ENTRY` 一律标 `entry_unobserved=true`（L0 只表示「这次没看到入口」）。入口词补阿拉伯语/波斯语（أضف ملفات / إرسال / بارگذاری）。新增 T18 6 项，分母 230 → 236。** **T21（R7 重测前）修四处：①隐藏文件框的入口条件改 `element_present`（挂载即可，可见/隐藏都算），条件与导航超时取 `max(nav_timeout,30s)`——R7-A 的 `securetransfer`/`fstmp` 等 `element_hidden` 必超时、`wdfiles` 被 15s 掐死；②full 模式选完文件后允许一次重观察再挑 submit/start，只观察、不二次选文件，并排除模式卡/分段卡/拖拽区（snapshare 的「Create code and share files」）；③分享链接排除社交分享域名与 `/dashboard` 等通用页，必须命中 token/文件名/下载端点，否则 `LINK_NOT_FOUND`（filexl 的 t.me、kipmi 的 /dashboard）；④导出把 `detail.direct_fetch` 写进 eval.json、L3-F 缺它直接失败；未执行 target 记 `NOT_EXECUTED`，coverage 按 seq 唯一、后批覆盖前批。新增 T21 10 项，分母 236 → 253。** **T22（R7 补跑前）把提交判据收成一份：R7 重测里 `securetransfer`/`share2file`/`khamli` 三站「规划放行、执行拒点」，根因不是缺表单判据，而是**三处各写一套**——规划看容器邻近（`sbNearFile`）、执行只看几何邻近（300/600px）、重观察复用执行那套；三站凑齐就触发 `SUBMIT_FORM_MISMATCH` 停批。现在 `training/submit_policy.py` 的 `can_submit()` 是唯一判据（form 内有文件框，或无 form 但容器/几何任一邻近），规划期 `_pick_submit`、执行期 `_submit_form_ok`、重观察 `_submit_control_usable` 全部调它；不满足就不选 submit，`submit_strategy=none` 并记 `submit_rejected=FORM_MISMATCH_RISK`（表单里 0 文件框记 `FORM_HAS_NO_FILE`）。同时：①文件框的入口条件**一律** `element_present`（`wdfiles.ru` 的 `#add_files_btn` 被判可见却永远等不到可见，45s 白等）；②CLI 超时单位兜底——`--nav-timeout/--page-timeout/--link-timeout/--download-timeout` 默认按秒，>600 自动按毫秒解释并告警，生效值 `effective_*_ms` 写进批次 options（R7 重测按协议传 45000 曾导致 23 站全 `INVALID_PLAN`）；③`reobserve` 写进 `execution.json` 与批次明细；④`detail.note` 进 eval.json（无则空串）。新增 T22 10 项，分母 253 → 263。** **T23（R7 补跑 11 站前）修三处：①分享链接必须有高熵证据——≥8 位且含字母+数字的非词典 token、匹配测试文件名、或显式 token/id 参数；``how-to``/``send-files``/``file-too-big``/``file-share-online`` 等文章 slug 与 ``/download/*.exe`` 安装包装不再冒充分享链接，policy 只认显式按钮/对话框信号，正文里的营销词不再改判（R7 补跑 5 站中招）；②``AUTH_REQUIRED`` 收紧为「可见密码框 + 用户名/邮箱/登录/注册文案」或登录 dialog，排除 optional / set a password / protect / cookie banner，可选密码页继续取链；③``detail.adjudicated`` 写进 eval.json。新增 T23 10 项，分母 263 → 273。** **T23b（T23 提交前）修真实全字母 token：高熵判据增加「≥10 位且 ≥2 大写 + ≥2 小写」分支，`transientfiles.com/f/hnpVwMwmYA`（R7 补跑 L3-T）不再误拒；同时让词典 slug 识别驼峰词，`FileSenderSetup` 仍算安装包。新增 T23 2 项，分母 273 → 275。** **T20（R8 前）挑战页不再当 L0：title 含 ``Just a moment`` / ``Checking your browser`` / ``Перевірка безпеки``，或 403 + Cloudflare 特征 → `BLOCKED` / `CHALLENGE_PAGE`；R6 批 7/8 的 up6.cc / veilshare.com / u.ua 三站由 L0 改判。新增 T20 6 项，分母 275 → **281**。** 修复范围与证据见 [docs/FIXES_T01.md](docs/FIXES_T01.md) 至 [docs/FIXES_T13b.md](docs/FIXES_T13b.md)、[docs/FIXES_T13c.md](docs/FIXES_T13c.md)、[docs/FIXES_T14.md](docs/FIXES_T14.md)、[docs/FIXES_T15.md](docs/FIXES_T15.md)、[docs/FIXES_T16.md](docs/FIXES_T16.md)、[docs/FIXES_T17.md](docs/FIXES_T17.md)、[docs/FIXES_T18.md](docs/FIXES_T18.md)、[docs/FIXES_T21.md](docs/FIXES_T21.md)、[docs/FIXES_T22.md](docs/FIXES_T22.md)、[docs/FIXES_T23.md](docs/FIXES_T23.md)、[docs/FIXES_T20.md](docs/FIXES_T20.md)。自动化验收通过不代表公网可用性：真实站点已验证 2 站（hostize=`L3-T`、uploadf=`L3-F`），其余为未获得证据或工具侧失败（见 `09_交付说明.md`），未做真实模型供应商调用；当前不以站点数量作为目标或门槛。

## 目录与阅读顺序

| 内容 | 入口 |
| --- | --- |
| Agent 接手规则 | [AGENTS.md](AGENTS.md) |
| 后续实施计划及验收条件 | [docs/AGENT_PLAN.md](docs/AGENT_PLAN.md) |
| 用途、参数、依赖、产物和调用约束 | [skills/file-share-training/SKILL.md](skills/file-share-training/SKILL.md) |
| 统一工作流说明 | [training/WORKFLOW.md](training/WORKFLOW.md) |
| 已有实现与命令参考 | [training/README.md](training/README.md) |
| 操作序列与数据库契约 | [training/data_interface.md](training/data_interface.md) |
| 验收报告及 13 项问题 | [training/验收报告_2026-12-04.md](training/验收报告_2026-12-04.md) |
| 机器可读问题清单 | [docs/issues.json](docs/issues.json) |
| 原始分阶段要求 | [todo_training.md](todo_training.md) |

## 安装与本地演示

推荐 Python 3.13，已验证版本为 3.13.14。当前依赖固定为 openpyxl 3.1.5、Playwright 1.65.2；需要安装对应 Chromium。验收不联网、不调用模型：`workflow.py` 会清除继承的 `LLM_API_KEY`。历史验收也验证过另一环境的兼容性，完整信息见验收报告。

```powershell
git clone https://github.com/pengwei3086-oss/skill.git
cd skill
python -m venv .venv
& ./.venv/Scripts/python.exe -m pip install -r training/requirements.txt
& ./.venv/Scripts/python.exe -m playwright install chromium

# 不依赖私人清单或历史库；仅在 127.0.0.1 上运行测试服务。
& ./.venv/Scripts/python.exe -m training.workflow --mode local-demo

# 完整本地验收；退出码来自真实断言（0=全绿，7=有失败，8=未充分测试），仍应读报告。
& ./.venv/Scripts/python.exe -m training.workflow --mode acceptance
```

macOS/Linux 可把解释器路径换成 `.venv/bin/python`，浏览器系统依赖按 Playwright 官方说明准备。这些平台尚未完成本项目独立验收，不能由 Windows 结果推断全部兼容。

结果写入 `training/output/workflow/<本次ID>/`，包括 `workflow.json`、`workflow.md` 及细项日志。`local-demo` 成功只证明本地集成；不会把公网可用性、独立契约失败或产品发布状态改为通过。

## 供其他 agent 调用

将 `skills/file-share-training/` 复制到自己的 `$CODEX_HOME/skills/`（未设置时通常为 `~/.codex/skills/`），使其可被发现；skill 仍依赖这个仓库的 `training/` 源码。

示例请求：

```text
使用 $file-share-training，project_root 指向此仓库。
先执行 acceptance 并阅读 docs/AGENT_PLAN.md，处理 T01。
不要进行公网操作或隐藏当前失败。交付变更、验证命令和结果说明。
```

也可不安装 skill，直接调用统一入口：

```powershell
# 明确项目路径，从任意目录调用
python <仓库路径>/skills/file-share-training/scripts/run_workflow.py --project-root <仓库路径> --python <解释器路径> --mode local-demo

# 公网回归需要自行提供清单和已验证数据库，并明确授权目标
python -m training.workflow --mode verify --input <清单.xlsx> --db <历史数据库> --only <精确URL>
```

清单至少有 URL 列，支持域名、IP、国家等字段。实际传输前仍需按范围确认；直链下载默认上限 64MB、落盘前预留 16MB 空间，当前只按小探针实测，不要当大文件传输工具。仓库没有附带私人网址清单、历史数据库、真实分享链接或模型凭据。可选模型接口自 T05 起接入 plan/execute/full/download/重训，回放路径不调用模型；真实供应商 smoke 仍未做。

## 后续工作

按 [agent 计划](docs/AGENT_PLAN.md)，T01–T07 与 T06 已完成（F01–F13 全部 fixed）：并发已实测双浏览器 + SQLite 同写，直链下载有 64MB 上限与磁盘预检；但断点续传、真实公网大文件与模型计费对账仍未做，不要据此宣称大文件能力。Step9 以后暂不启动；不自动扩站、不添加管理平台、不把失败测试改成跳过。本轮**没有新增任何 CI 配置**：门禁只由 `python -m training.workflow --mode acceptance` 的真实退出码表达，避免把已知失败配置成绿色。

本仓库尚未选择开源许可证；公开可见不等于已授予任意再分发许可。许可证由仓库所有者决定。

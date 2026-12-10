# T23：R7 补跑 11 站前整改（高熵 token / 可选密码 / 复核留痕）

**仓库** `E:\desk\爬虫\skill` @ `31089af`（T22 已提交；T23 在工作区，未提交）
**门禁** 263/263 → **273/273**（+10），独立契约 12/12、工作流自测 6/6
**验收** `training/output/workflow/20261210-151304-b3344fec/workflow.json`：30 阶段全 passed、
exit 0、`product_release_approved=true`、`limitations=[]`，10m46s。

## 1. 为什么做这三件事

R7 补跑（13 站，`r7/retest2`）跑完后，8 个 TOOL 站里有 5 站是**工具判据错**而不是站点不可用：

| 站 | 现象 | 根因 |
| --- | --- | --- |
| `khamli.com` | `share_url=/how-to/send-files-quickly-between-devices`，policy 判 `requires_auth` | 文章 slug 被当成 token，正文 `login required` 被当成账号证据 |
| `speedyshare.app` | `/send-files`，`SHARE_LINK_NOT_VERIFIED` | 同上 |
| `snapshare.io` | `/file-share-online-without-login`，policy 正文词带偏 | 同上 |
| `transfernode.link` | `/file-too-big-for-email`，`policy_evidence` 为空 | 同上 |
| `tempfile.link` | `/download/FileSenderSetup.exe`，原判 ENV | `/download/...` 命中下载端点就放行，实际是站点安装包 |
| `share2file.com` | 「Upload successful!」+ `download.php?token=…` 被丢掉 | 「Set a password (optional)」被旧登录模态规则判 `AUTH_REQUIRED` |
| `upload.my` | 页面明写「No signup」，却判 `AUTH_REQUIRED` | cookie 横幅里的密码框被判登录 |

旧规则的两个洞：

- `_strong_signal` 把「路径最后一段 ≥6 位且全是 `[A-Za-z0-9_-]`」当高熵 token——文章 slug 恰好符合；
- `_JS_LOGIN_MODAL` 只要看见**任意可见密码框**就判登录，不看它在不在登录表单里、是不是可选。

## 2. 改动

### F-R7-11 高熵 token（新增 `training/link_policy.py`）

纯函数、无浏览器依赖：

- `is_high_entropy_token(v)`：**≥8 位 + 同时含字母和数字 + 非词典 slug**。词典 slug 判定为「每段都能由常见词拼出且无大写」，`send-files-quickly-between-devices` / `sendfiles` 都拒；`AbC123xY` / `JkKSs9GH…` 保留；
- `share_token_evidence(url, token, filename)`：四种硬证据——测试文件 token、测试文件名、**显式 token/id 参数**（`token`/`code`/`id`/`path`/`file`/`f`/`s`…，值必须再过高熵）、高熵路径段。`e=1796842495`（时间戳）与 `f=338754`（数字序号）不算；
- `installer_reason` / `slug_reason`：安装包与文章 slug 的排除理由。

接入 `training/executor.py`：`_exclusion_reason`（拒时给理由，写进 `link-candidates.json`）、`_strong_signal`（硬门）、`_score_candidate`（slug/安装包减 5 分）。

**policy 只认显式信号**：`classify_storage_policy` 在 `signals.explicit` 存在时，`auth` / `paid` / `p2p` / `captcha` 全部只看显式按钮/dialog/表单文本或真实控件信号，正文里的 `login required` / `upgrade to pro` / `sender must stay online` / `Verify you are human` 不再改判。没有 `explicit` 字段时退回旧行为，旧批次与旧测试判据不变。显式文本统一 lower 后再匹配词表。

### F-R7-12 收紧 AUTH_REQUIRED（新增 `training/auth_policy.py`）

JS 只采集（`_JS_AUTH_SIGNALS`）：可见密码框的 label/placeholder/所属表单与祖先文本、容器 class/id、可见 dialog 文本、可见按钮文案；语义判定全在 Python 侧 `classify_auth_signals`，便于单测。

只有两种算 `AUTH_REQUIRED`：

1. **认证型密码框** —— 可见密码框 + 用户名/邮箱/登录/注册文案（密码框上下文或页面标题），且不是 optional/set-password/protect、不在 cookie 横幅里；
2. **登录对话框** —— 可见 dialog 含登录文案，且不是 cookie/consent。

`detect_login_modal` 改用这套判据（旧的 `_JS_LOGIN_MODAL` 已删）。`page_signals` 同时给出 `password`（有没有可见密码框，供 `probe_link_policy` 记「链接需要密码」）与 `auth_password`（认证型，只有它进 policy）——**可选密码页继续取链**。

### F-R7-13 `adjudicated` 进 eval.json

`export_eval.py` 把 `detail.adjudicated` 原样写进每站 JSON（有才写 key），checkpoint 侧字段不动。R7 补跑里 5 处按截图/curl 的改判以后能在 eval 里直接看到依据。

## 3. 测试（`check_t23`，10 项，全本地 fixture）

高熵判据 8 位/6 位/纯数字/词典 slug 正反例；四种硬证据与时间戳反例；四个真实 slug + `/download/*.exe` 全拒而带高熵 token 的文章地址仍保留；整页采集过滤 slug 且理由可查；可选密码不算登录并能取链；cookie 横幅不算登录；真登录（标题+密码框、登录 dialog）仍判 `AUTH_REQUIRED`；正文营销词不改判 policy；`adjudicated` 导出与「无复核不写 key」。

## 4. 改动的既有 fixture（2 处，规则变更不是放宽）

`training/tests/check_t21.py` 里用作「好链接」的 `/s/AbC123`（6 位）改成 `/s/AbC123xY`（8 位含数字），fixture 与两处断言同步，并在用例说明里写明「T23 起 6 位短码不再算高熵」。`training/tests/upload_server.py::_store` 的分享码加字母前缀（避免随机纯数字触发新规则）。两处都是**测试 fixture**，不是业务断言放宽；测试意图（token 型路径仍可用）不变。**其它既有断言一条未改**：`check_t08/t10/t11/t13/t13c/t14/t15/t16/t17/t18/t19/t21/t22` 原样通过。

## 5. 自查中发现并修掉的自身缺陷

1. `page_signals` 首版把 `collect_auth_signals()` 的**原始 JS 数据**当成分类结果，取 `has_visible_password`/`auth_password` 全是 `None` → 所有真登录页判不出 `AUTH_REQUIRED`。改成先过 `classify_auth_signals()`，原始与分类结果分别存放。
2. 显式文本来自 DOM、大小写不统一，而词表全小写 → `Login required` 匹配不到 `login required`。在 `classify_storage_policy` 里统一 lower。
3. 首版只收紧了 auth/paid，正文里的 `sender must stay online` 和 `Verify you are human` 仍把 policy 带成 P2P / captcha。现在 p2p/captcha 在显式判据存在时也只看控件信号与显式按钮文本。
4. 两处测试自身笔误：`token` 样例 URL 没带 token、带 `/blog` 的地址被既有 `/blog` 排除规则先拒；`login-dialog.html` 的弹窗需要先点 Upload 才出现。均已修正。
5. **第一次门禁在 `check_executor` 失败三项**（`/paid.html` 付费、`/p2p.html` P2P、付费阻断上传）：首版「policy 只认按钮/dialog」把**产品页正文里的门槛说明**也排掉了——`Upgrade to Pro plan to upload files` 在 `<p>` 里、按钮只有 `Pricing`。改为按**标题**区分：标题命中登录/付费/P2P 门槛词（`Login required` / `Upgrade to Pro` / `Peer to peer transfer`）说明是产品页，允许正文信号；文章页标题（`How to share files`）仍只认显式控件文本。这样 R7 的假 policy（博客正文）与既有真 policy（产品页）同时成立，两项测试各自 21/21、10/10 通过。

6. **第二次门禁又失败两项**（`check_executor` 20/21、`check_replay` 11/12），都是 `LINK_NOT_FOUND`。根因不在业务判据：`training/tests/upload_server.py::_store` 用 `uuid.uuid4().hex[:10]` 生成分享码，约 **5%** 概率截出纯数字串，按 T23「字母+数字」规则被判低熵——门禁随随机数变红。修的是 fixture：固定加字母前缀 `"a" + uuid4().hex[:9]`，保留随机性又贴近真实 token；业务判据不放宽。

**门禁过程（如实记）**：第一次 acceptance 273/273 计数正确但 `check_executor` 阶段失败（exit 7），根因如上第 5 条；第二次在 `check_executor`/`check_replay` 失败，根因如上第 6 条；两次都只改测试/fixture 或收紧后的判据边界，没有为了通过而放宽 T23 的核心规则；第四次全绿（30 阶段）。

## T23b（T23 提交前）：真实全字母 token

**问题**：`transientfiles.com/f/hnpVwMwmYA`（R7 补跑 L3-T）是 10 位全字母 token，
T23 的「含字母+数字」口径会误拒，把已下载成功的站判成 `LINK_NOT_FOUND`。

**改动**（`training/link_policy.py`）：

- `is_high_entropy_token` 两种口径满足其一：①≥8 位且含字母+数字；②**≥10 位且 ≥2 大写 + ≥2 小写、全字母**。
- `_covered_by_slug_words` 去掉「有大写就不是 slug」的早退，改为统一 lower 后**递归回溯**词典覆盖：
  `FileSenderSetup` → `file`+`sender`+`setup` 仍判安装包；`hnpVwMwmYA` 无词典前缀仍是高熵。
- 词表补 `sender` / `setup` / `install(er)` / `manager` / `client` / `desktop` / `probe`。

**保持 False**：纯数字 `338754`、6 位短码 `AbC123`、词典 slug、`FileSenderSetup`。

**测试**：`check_t23` +2 项 → 12/12（大小写混合正反例、`transientfiles.com/f/hnpVwMwmYA#file-link`
的 `path_token` 正例 + `_strong_signal` / `_exclusion_reason` 端到端）。分母 273 → **275**。
`check_executor` 21/21、`check_replay` 12/12。业务判据没有放宽——只补了真实站点的合法形态。\n**验收** `training/output/workflow/20261210-153339-9b8485d5/workflow.json`：30 阶段全 passed、exit 0、`product_release_approved=true`、`limitations=[]`，10m53s。

## 6. 边界（本轮没做的）

- 高熵阈值和词典表是保守起点：6 位真分享码（如 kipmi 的 `JP594A`）会被工具拒，只能靠人工 `direct_fetch` 还原——协议已被允许。
- `classify_storage_policy` 无 `explicit` 字段时仍走旧正文判据（兼容旧 checkpoint/旧测试），新批次由 `page_signals` 提供显式字段才收紧。
- 真 P2P 站点若把「sender must stay online」只写在正文里，现在不会被判 P2P（保守方向，不误判）；按钮/dialog 里有显式文案仍可识别。
- 补跑（剩余 11 站）没跑——等确认 T23 可以提交后开新批次（按协议，换代码必须新开批次）。

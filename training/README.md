# training/ 临时文件共享服务训练模块

本目录实现「上传测试文件 → 保存分享链接 → 下载测试文件 → 校验文件 → 保存操作次序表 →
按次序表回放」的训练链路。

**验收状态（2026-12-06，T06 刷新）**：`python -m training.workflow --mode acceptance`
默认跑 30 组自测 **293/293**（原 89 + T01–T05 正反例 42 + T06 并发/文件边界 21 + Step8 的 2 + T08 的 6 + T09 的 6 + T10 的 7 + T11 的 14 + T13 的 13 + T13c 的 6 + T14 的 6 + T15 的 6 + T16 的 6 + T17 的 6 + T18 的 6 + T19 的 7 + T21 的 10 + T22 的 10 + T23 的 12 + T20 的 6 + Q02 序列包契约 12）、独立契约 **12/12**、工作流自测 **6/6**，
三项分母都写进 `workflow.json` 的 `test_totals` 并与发布分母核对。T01–T05 修复了 F01–F11，
**T06 修复了 F12/F13**：单站调用改为任务局部计数并与全局对账、真实双浏览器并发 + SQLite 同写、
硬中断保留已完成项、HTML 只探测头部、直链下载按上限早拒并分块落盘（默认 64MB，仅小探针实测）。
裁剪套件或分母不符返回 `incomplete`（exit 8），不再以 0 冒充通过。
历史说明见 [验收报告](验收报告_2026-12-04.md)，统一验收和 skill 调用方式见 [WORKFLOW.md](WORKFLOW.md)；Step9 验收矩阵与前置 fixture（**准备稿，Step9 本体未实现**）见 [STEP9_TEST_MATRIX.md](STEP9_TEST_MATRIX.md)。

**当前进度：Step1（统一输入/入口/配置）、Step2（契约版本化、数据库迁移、重导出）、
Step3（会话化浏览器、稳定定位、条件等待）、Step4（规则/LLM 规划与计划校验）、
Step5（通用动作执行器、真实上传、分享链接提取与复核）、
Step6（真实下载、字节与 SHA-256 校验、一次性链接识别）、
Step7（脱离训练的回放、失效标记与重训晋级、随机候选池）、
Step8 第一阶段（批量选择、逐站检查点、失败隔离、恢复与上传复用）、
Step8 第二阶段（结构化日志与脱敏、完整统计口径、模型调用预算、有限并发、
自动化回归测试程序 `verify_all.py`）已完成并实测。**
Step9+（保存时间验证）尚未实现，本文件不会把未实现的能力写成可用功能。

相关文档：

- `../todo_training.md`：全部 Step 的要求与验收条件
- `data_interface.md`：**数据契约**（字段、动作、条件、状态、迁移规则、执行器 API、上传/下载 JSON 示例）
- `models.py` / `store.py`：契约与存储；`plan_validator.py`：候选筛选与计划校验
- `browser.py`：浏览器会话；`executor.py`：动作执行、上传训练与下载校验
- `replay.py`：次序表回放、统一实际传输、显式重训
- `batch.py`：批量选择、逐站检查点、重试、恢复判定、串行/有限并发执行
- `runlog.py`：结构化日志与脱敏；`budget.py`：模型调用预算；`stats.py`：批次统计口径
- `verify_all.py`：**自动化回归测试**（读清单 + 库内次序表，逐条回放并验收）
- `tests/check_browser.py`、`tests/check_planner.py`、`tests/check_executor.py`、
  `tests/check_downloader.py`、`tests/check_replay.py`、`tests/check_batch.py`、
  `tests/check_stats.py`：Step3/4/5/6/7/8-1/8-2 自测（91 项；本轮 batch +1、stats +1）
- `tests/check_contract_examples.py`：校验 `data_interface.md` 的 JSON 示例（跳过占位符块）
- `tests/check_step9_fixtures.py`：Step9 前置 fixture（TTL 到期 / 暂态失败 / 状态查询）
- `tests/check_t01.py`–`check_t05.py`：修复项正反例（42 项），T07 起由 workflow 默认执行
- `tests/check_t06.py`：并发/调用计数/文件边界正反例（21 项），T06 起由 workflow 默认执行

---

## 1. 当前能力与边界

| 模式 | 命令 | 会做什么 | 不会做什么 |
| --- | --- | --- | --- |
| `list` | `--mode list` | 读取清单、校验、规范化、去重、筛选、打印/导出名单 | 不启动浏览器、不写数据库、不联网 |
| `plan`（默认） | `--mode plan` | 用持久会话观察首页（含 iframe / 隐藏 input / 浮层），生成上传/下载次序表 → 结构校验 → 入库（版本化）→ 导出 JSON | **不上传文件、不下载、不做哈希校验** |
| `export` | `--mode export` | 从数据库重新导出次序表（JSON + 四列表 markdown） | 不重新规划、不启动浏览器 |
| `execute` | `--mode execute` | 生成/加载测试文件 → 统一规划器（模型+规则，或读取 `--plan`）→ 真实提交 → 提取分享链接 → **新上下文**复核 → 写 `runs`/`artifacts`/证据 | **不下载、不做哈希校验**；`verified` 仍不会被写 |
| `full` | `--mode full` | 上传（同 `execute`，可用 `--plan`）→ 关闭上传页面 → **新上下文**下载（统一规划器重新规划）→ 字节数/SHA-256 校验 → 写下载次序表与运行记录 | 不重放历史链接（一次性链接会被消耗） |
| `download` | `--mode download` | 按 `--artifact-id`（或 `--share-url + --sha256`）重新下载并校验；下载计划走统一规划器 | 不重新上传；链接失效时直接报错 |
| `replay` | `--mode replay` | 加载已验证的上传/下载次序表 → 新文件上传（新上下文）→ 捕获**新链接** → 新上下文下载 → 哈希校验 | **不规划、不调用模型**；不复用训练链接/文件；失败标 `stale` |
| `transfer` | `--mode transfer` | 统一实际传输：指定服务，或从「近期回放通过」的候选池随机选；执行前先加载双次序表 | 未验证/仅生成过的服务不会进入随机池 |
| `stats` | `--mode stats --resume <batch_id>` | 从 `batches`/`batch_items`/`runs`/`artifacts` 重算批次统计，写 `batch_stats_*.json/md` | 不启动浏览器、不重跑站点、不改运行结果 |

`plan` 产出的次序表都是「规划结果」：`status=generated`。`execute` 会真实上传，
但上传成功也只写 `runs.status=succeeded` 与 `artifacts`，**不会**把次序表标成 `verified`。
只有 `full`/`download` 拿到文件、字节数与 SHA-256 都一致后，才把上传与下载两张次序表标 `verified`。
`share_verified` 仅表示「新上下文能打开分享页并看到文件线索」，不是「文件可下载」。
`replay`/`transfer` 每次都生成新的测试文件与新链接，只有本次文件字节数与 SHA-256 都对才计成功；
失败会把对应版本标 `stale`（`is_current=0`，行与证据保留），**不会**自动改表或计为原表成功。
旧库里的 `legacy_success` 只是历史原值，不参与成功统计。
字段、动作、条件、状态与迁移规则的完整定义见 `data_interface.md`。

---

## 2. 实测环境

以下版本是本机实际检查结果，不是抄来的推荐值：

| 组件 | 实测版本 | 位置/说明 |
| --- | --- | --- |
| 操作系统 | Windows（`<PROJECT_ROOT>`） | 命令行使用 Git Bash |
| Python | 3.13.14 (CPython, MSC v.1944 64bit) | `<PYTHON_EXECUTABLE>` |
| openpyxl | 3.1.5 | 读取输入清单 |
| Playwright | 1.65.2 | 浏览器封装底层 |
| Chromium | 1255 / Chrome for Testing 159.0.8154.6 | `%LOCALAPPDATA%\ms-playwright\chromium-1255\chrome-win64\chrome.exe` |
| openai | **未安装**（可选） | 未设置 `LLM_API_KEY` 时走规则规划，不会导入该包 |

> 注：`Google_search/.venv` 属于另一条工作线（Python 3.14.5），**不是**本模块的运行环境，
> 两个项目共用同一个 venv 容易互相污染依赖，建议保持分开。

---

## 3. 安装与启动（实测命令）

```bash
# 1) 安装依赖（openpyxl + playwright）
python -m pip install -r training/requirements.txt

# 2) 安装浏览器（Playwright 不带 Chromium，这一步不能省）
python -m playwright install chromium

# 3) 从项目根目录运行
python -m training.train --mode list --limit 5
```

若习惯旧写法，`python training/train.py ...` 也能运行（入口里做了包路径兜底），
但**推荐 `-m` 方式**：它不依赖当前工作目录，`store` 等模块按包名导入，不会再出现
“换个目录就 ImportError”的问题。

选择模型（可选，默认不启用）：

```bash
export LLM_API_KEY="<你的 key>"
export LLM_BASE_URL="https://<兼容接口域名>/v1"
export LLM_MODEL="<模型名>"
export TRAIN_PROXY="http://127.0.0.1:7897"   # 需要代理时
```

只通过这些环境变量传入凭据；代码和文档里不写真实 key。

---

## 4. 命令行参数

```
python -m training.train [--mode list|plan|export|execute|full|download|replay|transfer|stats]
                         [--input XLSX] [--sheet 名称] [--limit N] [--url 站点]
                         [--output-dir 目录] [--delay 秒] [--show N] [--json-out 路径]
                         [--export-dir 目录] [--service-id ID]
                         [--test-file 路径] [--plan 次序表.json]
                         [--link-timeout 秒] [--download-timeout 秒] [--nav-timeout 秒]
                         [--artifact-id ID] [--share-url URL] [--sha256 哈希] [--size 字节]
                         [--upload-plan JSON] [--download-plan JSON]
                         [--upload-version N] [--download-version N]
                         [--random] [--since-days 天] [--min-size 字节] [--max-size 字节]
                         [--storage-policy 形态] [--seed N] [--retrain-on-failure]
                         [--batch] [--resume [BATCH_ID|latest]] [--only 列表]
                         [--only-file 文件] [--only-failed] [--skip-recent 天]
                         [--retry N] [--retry-delay 秒] [--force]
                         [--page-timeout 秒] [--concurrency N] [--log-dir 目录]
                         [--llm-max-calls N] [--plan-rounds N] [--explore] [--headed]
```

| 参数 | 作用 |
| --- | --- |
| `--mode` | `list` / `plan`（默认）/ `export` / `execute`（真实上传）/ `full`（上传+下载）/ `download`（按记录下载）/ `replay`（次序表回放）/ `transfer`（统一实际传输）/ `stats`（重算批次统计） |
| `--input` | 输入 xlsx，默认项目根目录 `网址筛查_可用清单结果.xlsx` |
| `--sheet` | 工作表名，缺省自动选择**首张含 URL 列**的工作表 |
| `--limit` | 处理上限（去重和筛选之后截取），必须是正整数；`--batch` 未指定时新批次默认 5 |
| `--url` | 只处理匹配的**单个**站点，可给域名、带协议 URL 或前缀；命中多个会报错并列出候选 |
| `--output-dir` | 输出目录，默认 `training/output`，数据库与 `runs/` 都在其下 |
| `--delay` | 站点间隔秒数，默认 1.0 |
| `--show` | 终端预览条数，默认 10，`0` 表示不打印 |
| `--json-out` | `list` 模式把名单导出为 JSON（含跳过原因与来源行号） |
| `--export-dir` | `export` 模式输出目录，默认 `<output>/exports/<时间戳>` |
| `--service-id` | `export` 模式只导出指定服务 |
| `--test-file` | `execute` 使用的测试文件；缺省自动生成。`--explore` 时同样用它（两者必须同时给） |
| `--plan` | `execute` 直接执行导出的上传次序表 JSON，不重新规划 |
| `--link-timeout` | 上传后等待分享链接出现的秒数，默认 30 |
| `--download-timeout` | 下载动作/分享页导航的超时秒数，默认 60 |
| `--artifact-id` | `download` 模式按 Step5 写回的测试文件记录下载（推荐） |
| `--share-url` / `--sha256` / `--size` | 直接给分享链接与原始哈希做下载校验（`--sha256` 必填） |
| `--upload-plan` / `--download-plan` | 回放时使用明确指定的次序表 JSON（不依赖库里的当前版本） |
| `--upload-version` / `--download-version` | 回放指定版本号（必须是 `verified`） |
| `--random` | 仅用于 `transfer`：从近期回放通过的候选池随机选站 |
| `--since-days` | 随机候选的回放时效，默认 7 天 |
| `--min-size` / `--max-size` | 随机候选的文件字节数范围，0=不限 |
| `--storage-policy` | 随机候选的存储形态过滤，默认 `anonymous_hosted`；空串=不限 |
| `--seed` | 随机种子，便于复现候选选择 |
| `--retrain-on-failure` | 回放失败后**显式**重训；独立记录，通过前不更新当前版本指针 |
| `--batch` | 批量模式，支持 `plan` / `full` / `stats`；逐站检查点、失败隔离、可恢复 |
| `--resume` | 恢复指定批次，省略值=`latest`；默认跳过已完成项 |
| `--only` / `--only-file` | 只跑指定列表（逗号分隔 / 每行一个 URL 或域名） |
| `--only-failed` | 只跑上一批次 `failed` / `blocked` 的站点 |
| `--skip-recent` | 跳过 N 天内已通过上传+下载校验的站点 |
| `--retry` / `--retry-delay` | 暂态错误重试次数（默认 1）与间隔（默认 3s）；账号/验证码/付费不重试 |
| `--force` | 恢复时连已完成项也重跑 |
| `--page-timeout` | 页面默认超时秒数（0=用配置值） |
| `--nav-timeout` | 导航超时秒数（0=用配置值 12s）；站点响应慢时调大 |
| `--concurrency` | 批量并发数 1-8，默认 1（串行）；每个任务独立浏览器会话 |
| `--log-dir` | 批量结构化日志目录，默认写该批次 `run_dir/batch.log`（另有 `.jsonl`） |
| `--llm-max-calls` | 本次运行模型调用上限，0=不限；超限降级到规则并记 `LLM_BUDGET_EXCEEDED` |
| `--plan-rounds` | 模型规划最多轮数 1-3（默认 2）；第一轮非法时带失败原因再问一次，预算用尽立即停止 |
| `--explore` | 规划时**真的选中测试文件**，用于捕捉「选择后才出现」的按钮；有站点侧效应，默认关闭 |
| `--headed` | 显示浏览器窗口，调试用 |

`execute` / `full` 必须用 `--url` 或 `--limit` 限定范围（真实提交有外部副作用），否则退出码 3。
`replay` 必须用 `--url` 或 `--service-id`；`transfer` 必须给服务或 `--random`；两者都不能同时给 `--random` 和指定服务。
`--batch` 目前只接受 `plan` / `full` / `stats`；`--resume`、`--only*`、`--skip-recent` 会自动打开批次模式。

退出码：`0` 正常（且结果确实为 succeeded）；`3` 输入/参数问题；`4` 缺少依赖；`5` 调用了未实现的能力；
`6` 次序表未通过结构校验；`7` 运行跑完但结果不是 succeeded（失败/阻塞/跳过）；
`130` 手动中断。

---

## 5. 浏览器会话与定位规则（Step3）

`browser.py` 不再是「打开-采集-关闭」，而是一站点一会话：

```python
from training.browser import SessionManager

with SessionManager() as manager:
    session = manager.open("https://example.com")   # 独立 context
    try:
        snap = session.observe(settle=True)          # 观察
        session.act("upload_file", "#file", "/tmp/t.txt")   # 动作（定位器当场重新解析）
        session.wait_for(Condition("element_visible", target="#share-link"))  # 条件等待
        snap2 = session.observe()                    # 再观察，同一活动页面
    finally:
        session.close()                              # 页面与 context 一起释放
```

**观察结果**（`PageSnapshot`）：真实 URL、标题、`<html lang>`/meta 语言线索、readyState、
控件列表、iframe 链路、Cookie 浮层、标签页数量，以及两类需要人看的说明：

- `warnings`：不确定项（如「页面含自定义元素，可能用 closed shadow root」）；
- `unsupported`：明确不支持的场景及代码（见下）。

隐藏的 `input[type=file]` 一律保留（`visible=False` 但仍在列表里），
不会因为不可见就被过滤掉。

**定位规则**（`ControlInfo.selector`）：

| 优先级 | 依据 | 示例 |
| --- | --- | --- |
| 1 | 唯一的 `id`（经 `CSS.escape`） | `#file-hidden` |
| 2 | `data-testid` / `data-test` / `data-qa` | `button[data-testid="upload"]` |
| 3 | `name` / `aria-label` / `placeholder`（唯一时） | `input[name="file"]` |
| 4 | 从最近的可唯一定位祖先拼路径 | `#form-a > button` |
| 5 | 仍不唯一时逐级补 `nth-of-type` | `#toolbar > button:nth-of-type(2)` |

关键修复：`nth-of-type` **只在同一父节点下的同类元素之间编号**（旧实现按整页同类标签累计，
会把第三个按钮算成 `nth-of-type(7)` 之类）。每个选择器生成后会回查命中数：

- 命中 1 个 → `unique=True`；
- 命中多个 → 记录 `match_count`，动作时直接抛 `AmbiguousLocatorError`，**不会默认点第一个**；
- 命中 0 个 → 抛 `LocatorNotFoundError`。

动作执行前一律在**当前页面**重新解析选择器（`session._locator`），
页面跳转后旧选择器自然失效，需要重新 `observe()`。

**frame 语义**：`ControlInfo.frame` 是 iframe 链路（`#up-frame`、`#a >> #b`），
`act(..., frame=target.frame)` / `wait_for(..., frame=...)` 在该 frame 内解析；
frame 不存在时抛 `LocatorNotFoundError` 并提示重新观察。

**Shadow DOM**：开放 shadow root 会穿透采集，选择器形如 `#shadow-host >> #shadow-file`，
可直接用于动作；closed shadow root 无法访问，此时观察结果里会出现
`CLOSED_SHADOW_ROOT_POSSIBLE`，并配合 `warnings` 说明「可能藏有控件」，不会谎称页面没有上传入口。

**条件等待**（`Session.wait_for`）：支持 `element_visible / element_hidden / element_enabled /
url_changed / url_matches / text_visible / text_absent / value_equals / download_started`；
`link_found / file_exists / hash_matches` 属于执行器语义，会话层明确拒绝（`UnsupportedScenario`）。

**上传与下载**：`wait_for_upload_complete(marker_selector)` 优先等站点自己的完成标识，
没有标识时退化为「file input 已选中 + 网络空闲」，只能当弱证据；
下载监听在会话创建时就注册，`click_and_download(selector, save_path)` 先注册再点击，
文件落到指定路径并返回本地路径。

**计数**：`session.stats()` 给出 `action_count`、累计耗时、`consecutive_no_progress`；
连续无进展超过上限（默认 3）抛 `NoProgressError`，避免空转。

**自测**（本地样例页面，不联网）：

```bash
python -m training.tests.check_browser
#   期望: 10/10 通过，最后一行「会话与上下文清理 ... 存活 context=0」
```

样例页面覆盖：隐藏 file input、同名按钮、同级按钮 `nth-of-type`、异步出现控件、
iframe、页面跳转、`target=_blank` 新标签页、Cookie 浮层、open/closed shadow root、下载事件。

---

## 6. 输入清单约定

默认输入 `../网址筛查_可用清单结果.xlsx`（156 条有效 URL，工作表 `可用清单(去重156)`）。

- 表头按**真实列名**识别：`URL`（必需）、`域名`、`IP`、`国家`；另外兼容 `序号`、
  `搜索关键词`、`合并来源` 等可选列。旧文件里的 `URL列表` 工作表不再被硬编码。
- 表头行在前 5 行内自动探测；`--sheet` 指定的表不存在时，报错会列出所有可用工作表。
- 每条站点保留 `source_file / source_sheet / source_row`（Excel 行号，从 1 计），
  便于任何结果回溯到原始清单的某一行。

**URL 规范化规则**（`training/loader.py: normalize_url`）：

| 处理 | 说明 |
| --- | --- |
| 补协议 | `a.example.com` → `https://a.example.com` |
| 全角转半角 | NFKC 归一化 |
| 主机小写、去尾点 | `WWW.Example.COM.` → `www.example.com` |
| 去默认端口 | `https://x:443` → `https://x` |
| 根路径归一 | `https://x/` → `https://x` |
| 保留 | **路径、查询参数、用户名密码**（不同服务入口不会被同域名合并掉） |
| 丢弃 | `#fragment`（不参与服务端请求，原始写法仍保留在 `original_url`） |
| 去重键 | 完整规范化 URL，**不按域名去重**；重复行单独记录并指向首次出现的行号 |

跳过原因（机器可读，写入摘要与 JSON 导出）：

`EMPTY_ROW`（空行）、`EMPTY_URL`、`NOT_TEXT`、`WHITESPACE_IN_URL`（多为说明行）、
`UNPARSABLE_URL`、`UNSUPPORTED_SCHEME:ftp` 等、`NO_HOST`、`INVALID_HOST`、`INVALID_PORT`。

---

## 7. 输出结构

```
training/output/
  training.db                      # 默认数据库（schema v2，已从 Step1 迁移）
  backups/                         # 迁移前/手工备份，与原件逐字节一致
  plans/                           # Step1 之前生成的旧计划，原样保留，不再写入
  exports/<时间戳>/                # export 模式产物：每版本一份 JSON + markdown + manifest.json
  test_files/                      # execute 自动生成的测试文件（trainprobe-*.txt）
  runs/<run_id>/                   # 每次运行独立目录，互不覆盖
    run_summary.json               # 输入统计、计数、入库动作、每条结果、错误
    plans/<domain>_<type>_v<版本>.json
    plans/<domain>_<type>_v<版本>.md   # 四列表：步骤 / 目标控件 / 操作 / 预期结果
    downloads/<domain>/            # 本次 run 的下载落盘目录（不与历史文件复用）
    evidence/<domain>/             # 上传证据
      01-upload-page.png
      02-after-upload.png
      03-share-page.png
      execution.json               # 每步动作、控件名、耗时、结果、错误
      execution.md                 # 同一份日志的表格版
      link-candidates.json         # 选中的链接 + 被排除项及理由
      share-verification.json      # 新上下文复核结果
      upload-result.json           # 本次上传的完整结论
    evidence/<domain>/download/    # 下载证据（Step6）
      01-share-page.png
      02-after-download.png
      03-recheck.png               # 下载后再次打开分享页（识别一次性链接）
      execution.json / execution.md
      file-verification.json       # 字节数、SHA-256、失败原因
      download-policy.json         # one_time / expiring / password / session_bound
      download-result.json
    evidence/<domain>/replay-upload/   # 回放证据（Step7）
      01-upload-page.png
      02-after-upload.png
      execution.json / execution.md
      replay-result.json           # 本次文件、链接、失败步骤、训练对照
    evidence/<domain>/replay-download/
      01-share-page.png
      02-after-download.png
      execution.json / execution.md
      replay-result.json           # 哈希校验结果、失败步骤、训练对照
    batch_checkpoint.json          # 批量检查点（逐项状态、阶段、run/artifact/链接）
    batch_summary.json             # 批次收尾摘要（同一份检查点 + selection 元信息）
    batch.log / batch.log.jsonl    # Step8-2 结构化日志（已脱敏；jsonl 便于机器读取）
    batch_stats.json / .md         # Step8-2 统计口径（每项含单位、分子、分母、说明）
```

回归测试（`verify_all.py`）的输出结构：

    <output>/verify_runs/<时间戳>[-标签]/
      report.json                  # 总体统计、逐用例检查项、可复现信息
      report.md                    # 人读版本（总体成功率 / 覆盖率 / 逐网址表）
      cases.csv                    # 逐用例明细（status、检查通过数、原因、run_id）
      probes/                      # 确定性测试文件（同一 seed 重跑字节相同）
      cases/<domain>-<token>/      # 每个用例的上传/下载证据与 replay-result.json

- `run_id` 形如 `20261129-223321-f3b3`（时间 + 短随机串），所以**新运行不会覆盖历史计划**；
  计划文件名带版本号，同一站点多次规划也不会互相覆盖。
- 写入 JSON 一律「先写 `.tmp` 再 `os.replace`」，中途失败不会留下半个文件。
- `run_summary.json` 的 `counts` 刻意不用模糊的 `success`：
  `attempted / page_ok / upload_plan_generated / download_plan_generated /
  no_upload_entry / invalid_plan / page_error`，另有观察侧计数
  `pages_with_iframe / pages_with_popup / with_warnings / with_unsupported`，
  以及 `save_actions`（`created / unchanged / kept_verified / empty / invalid`）。
  「生成计划」不等于「传输成功」。
- 每条结果带 `observation` 段（页面 URL、标题、语言、控件数、file input 数、iframe 链路、
  浮层、warnings、unsupported、候选数、站内导航），用来判断「没找到上传框」是真没有还是看不进去。
- 摘要另有 `upload_sources`（rule/llm/rule_fallback）、`download_skips`（如
  `DOWNLOAD_NEEDS_SHARE_PAGE`）、`languages` 三段独立统计，不合成单一成功率。
- `execute` 的摘要 `schema=training_run_summary/step5`，计数分为：
  `upload_succeeded / share_link_found / share_verified / anonymous_hosted /
  p2p_sender_online / blocked_auth / blocked_captcha / blocked_payment /
  link_not_found / share_link_unverified / locator_ambiguous / timeouts / failed`，
  另附 `by_storage_policy`。**没有单一 success 字段**。
- `full` 的摘要 `schema=training_run_summary/step6`，除上传计数外还有
  `download_succeeded / hash_matched / hash_mismatch / size_mismatch / invalid_file /
  link_consumed / no_download_entry / download_timeouts / one_time_link / expiring_link`。
  **`hash_matched` 才是「下载成功」的唯一依据**。
- `download` 模式的摘要 `schema=training_run_summary/step6-download`，只针对一条 artifact。
- `replay` / `transfer` 的摘要 `schema=training_run_summary/step7`，计数分：
  `transfer_succeeded / replay_upload_succeeded / replay_download_succeeded / hash_matched /
  stale_marked / same_file_rejected / reused_link / link_consumed /
  retrain_triggered / retrain_succeeded / retrain_promoted`。
  `selection` 段记录选择方式、筛选条件、完整候选池、跳过的候选、最终 `service_id` 与
  本次加载的上传/下载次序表版本。**没有单一 success 字段**。
- 摘要末尾的 `browser` 段记录 `sessions_opened / sessions_alive / started`，
  跑完应为 `sessions_alive=0, started=false`（上传复核、下载、下载后复核各开独立上下文）。

---

## 8. 数据库与历史数据保护

数据库已从 Step1 的两表结构迁移到 schema v2（`services` / `sequences` / `runs` /
`artifacts` / `observations` / `schema_meta`）。字段定义见 `data_interface.md` §2。

> Step3/Step4/Step5/Step6/Step7 都没有 schema 变更、不需要迁移（`artifacts` 的下载字段、
> `observations.kind` 在 Step2 已存在）。Step8 第一阶段只**增量新增** `batches` /
> `batch_items` 两张表，不改已有表；`init_db()` 对旧库会自动补建（CREATE IF NOT EXISTS），
> 不移动、不删除历史数据。Step5/6/7 只在 `runs` / `artifacts` / `observations`
> 里写真实运行数据；历史库默认路径 `training/output/training.db` 在这些步骤期间没有被写入
> （所有实测都在独立 `--output-dir`）。

Step7 的状态语义：

- 回放成功 → 版本保持/恢复为 `verified, is_current=1`，并刷新 `last_passed_at`。
- 回放失败（定位、动作、提取、哈希）→ `status='stale', is_current=0`，
  旧行、步骤 JSON、历史 `runs` 与证据全部保留；具体失败步骤写入 `runs.error_message`
  与 `observations(kind='replay_result')`。
- 显式重训生成新版本（`generated`），只有重新完成上传+下载哈希校验后才由
  `mark_sequence_verified` 晋级为 `verified, is_current=1`；旧 `stale` 版本继续留档。
> Step3 之前（Step2 期间）
> 生成的次序表仍是 `generated`，选择器质量较差但未被标成可用；重新规划会因步骤变化生成新版本，
> 旧版本保留在 `sequences` 里可追溯。

**本机实际迁移结果**（`training/output/training.db`）：

| 项 | 迁移前 | 迁移后 |
| --- | --- | --- |
| 服务 | 8 | 8（`service_id` 按入口 URL 重新生成） |
| 次序表 | 16 | 9（7 条空步骤的上传计划不迁移，留在 legacy 表） |
| 状态 | 无 `status`，`success=0` | 全部 `generated`，`legacy_success=0` |
| 备份 | — | `backups/training-pre-step2-migration-20261129-224200.db` |

保护措施：

1. **迁移前自动备份**：`store.init_db()` 在检测到旧结构时先复制一份到 `backups/`，
   复制用文件级 `shutil.copy2`，与原件逐字节一致，可直接用 SHA-256 核对。
   （已核对该备份与 Step1 的 `training-20261129-223051.db` 表内容完全一致。）
2. **旧表保留**：`services_legacy_step1` / `sequences_legacy_step1` 原样留档，代码不再读取。
3. **旧成功值不升级**：`success` 只迁移到 `legacy_success`，永远不写进 `status`。
4. **迁移可重复**：`schema_meta.schema_version=2` + 旧表改名检测，第二次运行不重复插入。
   迁移在单个事务内执行（已实测：中途抛错后表结构与 8/16 行数据完整回滚）。
5. **已验证版本不被顶掉**：新生成的 `generated` 版本遇到 `verified` 版本时只作候选
   （`is_current=0`）；相同步骤重复生成返回 `unchanged`，不会无限加版本。
6. **空结果不覆盖**：本次生成 0 步时直接跳过，不动库里已有的非空计划。

从数据库重新导出（不重新规划、不需要浏览器）：

```bash
python -m training.train --mode export
python -m training.train --mode export --export-dir training/output/exports --service-id srv_xxxx
```

想在不碰历史库的情况下试跑，务必指定独立目录：

```bash
python -m training.train --mode plan --url hostize.com --output-dir training/output/step2_smoke
```

---

## 9. 验收自测（均为实测通过的命令）

```bash
# 1. 全量加载 156 条，不启动浏览器
python -m training.train --mode list --show 0
#   期望: 数据行 157；有效 156；跳过 1（EMPTY_ROW）；未启动浏览器

# 2. 选择单个站点（三种写法等价）
python -m training.train --mode list --url hostize.com --show 2
python -m training.train --mode list --url "https://www.hostize.com/" --show 2
python -m training.train --mode list --url hostize --show 2

# 3. 错误提示
python -m training.train --mode list --input nope.xlsx        # 退出码 3，打印绝对路径
python -m training.train --mode list --sheet 不存在的表        # 退出码 3，列出可用工作表
python -m training.train --mode list --limit 0                # 退出码 3
python -m training.train --mode execute                       # 退出码 3，要求 --url 或 --limit

# 4. 单站点规划（隔离目录，不写历史库）
python -m training.train --mode plan --url hostize.com --output-dir training/output/step4_smoke --delay 0
#   期望: up=v1(created) down=v0(skipped: DOWNLOAD_NEEDS_SHARE_PAGE)；
#         同一站点再跑一次为 unchanged

# 4b. 探索模式：真的选中文件，捕捉「选择后出现的新按钮」
python -m training.train --mode plan --url hostize.com --output-dir training/output/step4_explore \
    --explore --test-file /tmp/step4.txt --delay 0
#   注意：会向站点提交文件选择，可能产生侧效应

# 5. 从库重导出（不启动浏览器）
python -m training.train --mode export --export-dir training/output/exports
#   期望: 9 份次序表（迁移后 8 download + 1 upload），manifest.json 写入

# 6. 契约示例可用作校验（只解析能解析的块；带 <占位符> 的片段跳过）
python -m training.tests.check_contract_examples
#   期望: 3 个序列示例问题数都为 0；数据示例若干；占位符块 skip（不算失败）

# 7. 浏览器会话自测（本地样例页面，不联网）
python -m training.tests.check_browser
#   期望: 10/10 通过；含「新标签页接管」；存活 context=0

# 8. 规划自测（规则/导航/多步/LLM 校验降级/语言，不联网）
python -m training.tests.check_planner
#   期望: 20/20 通过

python -m training.tests.check_t05
#   期望: 7/7 通过；模拟模型 → full 端到端、已校验计划、非法响应降级、
#          预算超限、无 key、回放 0 调用、重训走规划器（本地站点，不联网）；含「入口条件来自导航前首页」「字面直链被拒」「模型步骤号乱序被拒」

# 9. 执行器与上传训练自测（本地真实收文件的 HTTP 服务，不联网）
python -m training.tests.check_executor
#   期望: 21/21 通过；包含「无链接不误报」「定位不唯一即失败」「P2P 单独分类」「logo 不绕过鉴权」「无下载不通过哈希」

# 10. 真实站点上传（隔离目录；会给站点提交一个 2KB 的测试文本）
python -m training.train --mode execute --url hostize.com \
    --output-dir training/output/step5_exec --link-timeout 25 --delay 0
#   实测: succeeded / anonymous_hosted / link=yes；
#   run_summary.json 里有 share_url、share_verification、execution

# 11. 执行导出的上传次序表（通用执行器）
python -m training.train --mode execute --plan <导出的 *_upload_v1.json> \
    --output-dir training/output/step5_replay --link-timeout 25

# 12. 下载与文件校验自测（本地真实上传/下载，不联网）
python -m training.tests.check_downloader
#   期望: 11/11 通过；含篡改、HTML 错误页、超时、一次性链接消耗、仅字节数不判成功

# 13. 真实站点完整流程：上传 → 新上下文下载 → SHA-256 校验
python -m training.train --mode full --url hostize.com \
    --output-dir training/output/step6_flow --link-timeout 25 --download-timeout 60
#   实测: up=succeeded / down=succeeded / hash=match；
#   上传与下载两张次序表都变为 verified

# 14. 按已有 artifact 再下载一次（不重新上传）
python -m training.train --mode download --artifact-id <art_...> \
    --output-dir training/output/step6_flow --download-timeout 60

# 15. 回放自测（本地真实上传/下载；含停用模型、页面改版、重训晋级、随机池）
python -m training.tests.check_replay
#   期望: 12/12 通过；含「上传回放不把 generated 升为 verified」「最近回放失败即移出候选池」
#        「重训相同步骤也生成新版本」「同域不同入口导出不覆盖」

# 16. 真实站点回放（需先在该 output-dir 完成一次 full 训练）
python -m training.train --mode replay --url hostize.com \
    --output-dir training/output/step7_flow --link-timeout 25 --download-timeout 60
#   实测: succeeded；新文件 2048B / 新 SHA-256 / 新分享链接；训练与回放结果分列

# 17. 统一实际传输：从近期回放通过的候选池随机选站
python -m training.train --mode transfer --random --since-days 7 --min-size 1 --seed 42 \
    --output-dir training/output/step7_flow --link-timeout 25 --download-timeout 60
#   实测: 候选池 1 个（hostize.com），最终 service_id 写入 selection 段

# 18. 按明确 JSON 回放（不依赖库里的 is_current）
python -m training.train --mode replay --url hostize.com \
    --upload-plan <upload_v1.json> --download-plan <download_v1.json> \
    --output-dir training/output/step7_flow --link-timeout 25 --download-timeout 60

# 19. 批量训练自测（本地站点；选择/重试/中断恢复/复用/重传）
python -m training.tests.check_batch
#   期望: 7/7 通过；含「full 批次 by_language 与 by_generation_source 不为 unknown」

# 20. 小样本批量规划（默认 5 个；失败隔离，可恢复）
python -m training.train --mode plan --batch --limit 5 --delay 1 \
    --output-dir training/output/step8_batch
#   摘要: runs/<id>/batch_summary.json；恢复用 --resume <batch_id>

# 21. 批量完整训练（上传+下载校验），恢复只跑未完成项
python -m training.train --mode full --batch --limit 5 --delay 1 \
    --output-dir training/output/step8_batch
python -m training.train --mode full --batch --resume latest --only-failed \
    --output-dir training/output/step8_batch

# 22. Step8 第二阶段自测（日志脱敏/预算/并发/统计口径/CLI 重算；不联网）
python -m training.tests.check_stats
#   期望: 10/10 通过；含 8 种脱敏边界形态与摘要 run 字段

# 23. 并发批量规划 + 结构化日志 + 统计
python -m training.train --mode plan --batch --limit 3 --concurrency 2 --delay 0 \
    --output-dir training/output/step8_phase2 --nav-timeout 30
#   产物: runs/<id>/batch.log(.jsonl)、batch_stats.json/.md

# 24. 从数据库重算同一批次的统计（不重跑站点）
python -m training.train --mode stats --resume latest --output-dir training/output/step8_phase2

# 25. 真实批量完整训练（上传+下载哈希；单站示例）
python -m training.train --mode full --batch --only hostize.com --nav-timeout 30 \
    --output-dir training/output/step8_phase2_full
#   实测: downloaded；端到端 1/1；日志与统计同目录

# 26. 自动化回归测试（先静态检查，再真实回放）
python -m training.verify_all --offline \
    --db training/output/_acceptance/live_full/training.db --only hostize.com
python -m training.verify_all --db training/output/_acceptance/live_full/training.db \
    --only hostize.com --nav-timeout 30 --link-timeout 45 --download-timeout 80
#   实测: 8/8 通过；同一 seed 的 probe SHA-256 跨次一致

# 27. 修复项正反例（T07 起已并入 workflow acceptance 默认门禁）
python -m training.tests.check_t01   # 期望: 8/8 通过（F01/F04 验收前置与精确匹配）
python -m training.tests.check_t02   # 期望: 8/8 通过（F02/F03 脱敏与下载目录约束）
python -m training.tests.check_t03   # 期望: 5/5 通过（F05–F08 统计口径与只读流程）
python -m training.tests.check_t04   # 期望: 14/14 通过（F09/F10 文件类型与版本契约）
python -m training.tests.check_t05   # 期望: 7/7 通过（F11 统一规划器，模拟模型不联网）
#   合计 42 项；与原有 89 项共同构成 acceptance 的 131 项分母

# 28. T06 并发与文件边界（真实双浏览器 + SQLite 同写；不联网）
python -m training.tests.check_t06
#   期望: 21/21 通过；与上面各项合计 293 项分母（含 T08 的 6 项、T09 的 6 项、T10 的 7 项、T11 的 14 项、T13 的 13 项、T13c 的 6 项、T14 的 6 项、T15 的 6 项、T16 的 6 项、T17 的 6 项、T18 的 6 项、T19 的 7 项、T21 的 10 项、T22 的 10 项、T23 的 12 项、T20 的 6 项、Q02 契约 12 项）
```

`list` 模式不碰浏览器的验证方式（进程内检查模块）：

```bash
python -c "import sys; from training.train import main; main(['--mode','list','--limit','2','--show','0']); print('playwright loaded:', 'playwright' in sys.modules)"
#   期望: playwright loaded: False
```

`plan` 模式是否真的做到「一站一会话、跑完全关」，看摘要里的 `browser` 段：

```bash
python -m training.train --mode plan --limit 3 --output-dir training/output/step4_smoke --delay 0
#   run_summary.json 中 browser = {"started": false, "sessions_opened": 3, "sessions_alive": 0}
#   同时可看到 upload_sources / download_skips / languages 三段独立统计
```

---

## 10. 规划规则（Step4）

规划器在 `analyzer.py`，候选筛选与校验在 `plan_validator.py`。

**流程**：观察 → 选候选 → 判断首页有没有文件框 → 没有就点一次同源入口链接再观察 →
（可选）选中文件触发后续按钮 → 生成步骤 → 统一校验 → 入库。

| 环节 | 规则 |
| --- | --- |
| 候选 | 只留与上传/下载相关的控件：文件框（含隐藏）、上传/下载入口、提交按钮、链接框、站内入口链接；按多语言关键词打分，**文件框永远保留** |
| 站内导航 | 只点同源、唯一、语义相关的入口链接，最多一跳；进不去上传页就退回入口，不留半截导航 |
| 多步流程 | `--explore --test-file` 时真的选中文件，重新观察后捕捉新出现的按钮；默认关闭以免触发站点侧上传 |
| 预期条件 | 关键步骤带可判定条件：入口用 `element_visible`（**在导航前的首页面上算**，不是导航后的内页），提交用 `element_visible(链接框)`；没有链接框时 `url_changed` 只是启发式判据，标为 `optional`（不中断执行），提取用 `link_found` |
| 下载 | 首页阶段一律跳过（`DOWNLOAD_NEEDS_SHARE_PAGE`）；只有拿到真实分享页且有真实下载入口才生成，且必须带 `file_exists` + `hash_matches` 校验 |
| 自包含 | 没有链接框时也会补一个 `extract_link(SHARE_URL)`（整页采集），导出的上传表因此能独立完成「上传 + 拿链接」 |
| 语言 | 先看 `html lang`/meta，再看文字脚本（西里尔/阿拉伯/汉字），最后看关键词；依据写进 `services.language_evidence`，与 `search_keyword` 分开存 |

**LLM 路径（T05 起统一接入训练流程）**：`analyzer.Planner` 把候选（含 selector/frame）、
任务目标、已执行动作、最近失败原因交给模型；`plan` / `execute` / `full` / `download` / 重训
共用这一入口，`--plan-rounds` 控制有限轮（1-3），每次调用先扣预算。模型只能挑候选、填参数，
输出经同一套校验；页面文字被明确标为数据，其中的「指令」不执行；任何 Python/shell/JS 片段
都会被拒绝。模型失败/非法响应会记录原因（`planning.llm_error`）并降级到规则，入库来源仍是
`rule`；预算用尽写 `budget_rejected`，不中断流程。**回放路径不构造 `Planner`，永远不调用模型。**

**校验会拒绝**：白名单外的动作、候选之外的定位器、错误参数类型、**模型给的步骤号不连续**
（不再靠重编号掩盖）、超过 12 步或累计超时、未知条件类型、`javascript:`/`data:` 导航、代码片段、
没有下载入口的下载计划、以及**无控件时用字面 URL 下载**（直链必须写成 `<SHARE_URL>` 这类运行变量，
避免模型用一句字符串就让执行器带着会话 Cookie 去请求任意地址）。

自测（本地样例，不联网，LLM 用注入的假客户端）：

```bash
python -m training.tests.check_planner
#   期望: 20/20 通过
```

## 11. 执行器与上传训练（Step5）

`executor.py` 的 `execute_sequence()` 是通用执行器，`train_upload()` 是一次完整上传。

**流程**：测试文件 → 打开入口页 → 阻断预检 → 规划（或读取 `--plan`）→ 逐步执行 →
等待/提取分享链接 → 新上下文复核 → 存储形态分类 → 写库与证据。

| 环节 | 规则 |
| --- | --- |
| 动作前 | 渲染变量（缺变量 → `MISSING_VARIABLE`）；navigate 必须是 HTTP(S)；文件必须存在；选择器命中数检查——**多个直接失败**（`LOCATOR_AMBIGUOUS`），0 个交给动作等待 |
| 动作后 | 有 `expected` 就校验；`optional` 失败只记录。文件类条件由执行器算，页面类交给会话层 |
| 失败处理 | 任一步失败立即停止，后续步骤不执行；`ok=false` + 具体错误码，**绝不因为有动作成功就判整次成功** |
| 测试文件 | 缺省生成 `trainprobe-<时间戳>-<8位>.txt`（2KB，无真实数据），记录字节数与 SHA-256；显式 `--test-file` 只接受现存非空 ≤256KB 的文件 |
| 链接提取 | 来源含当前页地址、`<a href>`、只读框、`data-*`、正文 HTTP(S)；解析相对/协议相对/无协议地址；排除首页、广告、帮助/条款/账号页、跟踪参数、`javascript:`/`blob:` |
| 可信门槛 | 分数 ≥6 且至少一条强证据（测试标识/文件名、`/s/ /d/ /share/ /download/` 路径、≥6 位末段标识）。只读框/剪贴板里的文案（如「Download」「复制链接」）**不会被拼成 URL**，来源本身也不再单独算强证据 |
| 新上下文复核 | 新开无 Cookie 上下文打开链接：HTTP 状态、最终 URL、文件名/标识、真实下载入口、密码框、截图。可达但看不到文件线索 → `SHARE_LINK_NOT_VERIFIED` |
| 分类 | P2P > 页面确实给出文件（匿名托管）> 账号 > 验证码 > 付费 > 未知；「页面确实给出文件」只认**测试文件名/标识**，logo.png 这类资源链接不算下载入口，也不能让登录页跳过鉴权判断 |
| 落库 | `runs(mode=upload)` + `artifacts` + `observations(upload_evidence)`；次序表仍是 `generated` |

**实测（hostize.com，2KB 测试文件，2026-12-02 修复后复跑）**：上传 26.6s，次序表 4 步
`navigate → upload_file → wait → extract_link`，得到 `https://www.hostize.com/s/...`；
新上下文 HTTP 200、页面含测试文件名与 Download；`storage_policy=anonymous_hosted`。
该站下载入口是 `<button>`，所以 `file_url` 为空、`download_control` 记录了按钮选择器（交给 Step6）。

**交付边界**：Step5 结束时 `share_verified=true` 只说明分享页可达且能看到文件线索，
**没有下载、没有哈希比对**，因此那时不能把次序表标 `verified`。
下载与哈希校验在 Step6 完成（见 §12），只有 `hash_matched` 才能说「文件可下载」。

---

## 12. 下载训练与文件校验（Step6）

`executor.train_download()` 从 Step5 的 `artifacts` 出发，`verify_file()` 负责最终判定。

**流程**：新上下文打开分享页 → 观察 → `plan_download(share_url=...)` 重新规划 →
保存下载次序表 → 执行 `download` → 落盘 → 字节/哈希校验 → 通过才 `record_download` 并标 `verified`。

| 环节 | 规则 |
| --- | --- |
| 入口 | 必须是 `artifacts.share_url`；HTTP 404/410 → `LINK_CONSUMED`，其它 4xx/5xx → `SHARE_LINK_UNREACHABLE` |
| 规划 | 只用**分享页快照**，不用上传首页；没有真实下载入口 → `NO_DOWNLOAD_ENTRY`；密码页 → `blocked / AUTH_REQUIRED` |
| 下载 | `download` 有 `selector` → 点击并等 `download` 事件（监听在会话建立时已注册，早于点击）；只有 URL → 用上下文 request 直接 GET |
| 落盘 | 每次 run 独立目录 `runs/<id>/downloads/<domain>/`；同名文件自动加序号，不覆盖、不复用历史文件 |
| 校验 | 先算哈希再判类型：存在、非空、字节数与 SHA-256 一致即通过，合法 HTML 原文件同样按哈希通过；HTML 仅作诊断。哈希不符的错误页、缺 SHA-256 一律失败（同尺寸的错文件也会过） |
| 哈希条件 | `hash_matches` 只校验本次下载落盘的文件（`DOWNLOADED_FILE`）；没有下载文件就报错，不会退回拿原测试文件自比 |
| 一次性 | 页面文案 + 下载后再次打开分享页（404/410）双重判断，写入 `observations(kind=download_policy)` |
| 标 verified | 只有哈希通过，才把下载次序表与对应的上传次序表都标 `verified`；失败只写失败运行记录 |

**实测（hostize.com，同一轮 2KB 测试文件）**：上传 19.5s 内完成，新上下文下载 1.6s，
落盘 2048 字节，SHA-256 `7c744875…` 与原文件完全一致；上传与下载次序表都变为 `verified`；
`link_policy.expiring=true`（页面写明链接有效期），`one_time=false`，下载后复核分享页仍 200。
单独用 `--mode download --artifact-id` 再下一次，同样哈希一致。

**下载次序表**（实测 4 步）：`navigate(<SHARE_URL>)` → `download(控件)` → `verify(file_exists
<DOWNLOADED_FILE>)` → `verify(hash_matches <ORIGINAL_SHA256>)`，两个校验条件都是机器可执行的。

---

## 13. 回放与统一实际传输（Step7）

`replay.py` 的 `replay_upload()` / `replay_download()` 只执行已验证次序表；
`run_transfer()` 是统一实际传输入口。

**回放流程**：加载次序表 → 生成本次新测试文件 → 新上下文打开入口 → 按保存顺序执行 →
提取**本次新链接** → 新上下文下载 → 字节数/SHA-256 校验 → 写 `runs` / `artifacts` / 证据。

| 环节 | 规则 |
| --- | --- |
| 次序表来源 | 默认当前版本（`is_current=1` + `verified`）；可指定版本号或明确 JSON；`generated`/`stale` 一律拒绝——**JSON 里声明的 `status` 也必须是 `verified`** |
| 模型 | 回放路径**不导入、不调用**规划器；自测把模型调用替换成炸弹，调用次数必须为 0 |
| 测试文件 | 每次重新生成，文件名和时间戳都不同；与训练基线 SHA-256 相同则 `REPLAY_SAME_FILE` 拒绝 |
| 上下文 | 上传与下载各用新的隔离上下文；下载不复用上传页面或 Cookie |
| 新链接 | 上传回放必须得到与训练不同的分享链接；相同则 `REPLAY_REUSED_LINK` 失败 |
| 成功判定 | 下载落盘文件的字节数与 SHA-256 都等于**本次回放文件**；HTTP 200、按钮点击成功都不算 |
| 失败判定 | 定位/动作/提取失败 → `status='stale', is_current=0`，记录步骤号、动作、选择器与错误码；行、步骤与证据保留 |
| 状态回写 | 成功后**只刷新本来就是 `verified` 的版本**；`generated`/`stale` 不会被上传回放晋级（上传回放只证明分享页可达，没有下载和哈希证据） |
| 重训 | 只有 `--retrain-on-failure` 才触发；运行模式为 `retrain_upload`/`retrain_download`；**即使步骤与失效版本完全相同也会生成新版本**，通过哈希后才晋级当前版本 |
| 统一入口 | `--service-id/--url` 用指定服务；`--random` 只从 `replay_candidates()` 里挑，摘要记录完整候选池与最终 ID |

**随机候选池条件**（`store.replay_candidates()`，逐条落在 SQL 的 WHERE 里）：当前上传与下载
次序表都 `verified`；**该服务最近一次** `replay_upload` 与**最近一次** `replay_download`
都成功且在 `--since-days` 内（一次失败近况就会把服务移出，不被更早的成功掩盖）；回放文件大小在
`--min-size/--max-size` 内；存储形态匹配 `--storage-policy`。未回放过的服务不会进入候选池。

**实测（hostize.com，同一 output-dir）**：

| 步骤 | 结果 |
| --- | --- |
| `--mode full` 训练 | 上传 26.6s、下载 18.1s，哈希一致；双次序表 v1 `verified` |
| `--mode replay` | 32.6s；新文件 2048B、新 SHA-256、新分享链接；hash=match |
| `--mode transfer --random` | 32.4s；候选池 1 个，选中 `srv_eb70f7cd5048`；`last_replay_download_at` 有值；新文件/新链接、hash=match |

三份文件字节数相同但 SHA-256 与分享链接都不同，回放结果与训练结果分别写入
`artifacts`（3 条）与 `observations(kind='replay_result')`（4 条）。

**本地 12/12 自测**覆盖：停用模型后完成新文件上传+下载+哈希；拒绝复用训练文件；
随机池只含回放通过服务，未验证服务与「最近一次回放失败」的服务都被排除；按版本/JSON 加载且
`generated` 的 JSON 被拒；上传回放不把 `generated` 升为 `verified`；重训相同步骤也生成新版本；
同域不同入口导出不互相覆盖；页面改版后第 3 步 `click` 报 `LOCATOR_NOT_FOUND` 并标 stale；
显式重训把 v2 晋级而 v1 保持 stale；重训下载失败时 v2 只作候选（`generated/is_current=0`），
当前指针不更新；指定 JSON 回放；统一入口记录候选池与双次序表版本。

**边界**：回放不会「修表」——选择器失效就失败并标 stale，需要人明确重训；
重训走 `train_upload()`，**同样不传 `llm_call`（不调用模型）**，它的运行记录与回放分开，
且通过前不会改变当前版本指针。

---

## 14. 已知限制（交给下一个 Step）

- **回放依赖保存的选择器**：页面结构变化会失败并标 stale；目前没有自动修复，
  必须显式重训。无 id 站点仍是深层 `nth-of-type` 路径，唯一但不够稳。
- **条件等待之外仍有固定 sleep**：`wait` 动作在没有 `expected` 时按固定毫秒等待
  （规则计划在没识别到链接框时会补一个 2s 的等待），每个动作后还有 150ms 稳定等待。
  这是有意的保守策略，但不是「纯条件等待」。
- **随机池需要历史**：冷启动时没有服务通过过「上传+下载」回放，`--mode transfer --random`
  会明确报 `NO_REPLAY_CANDIDATE`，不会退回整张清单随机。
- **模型只在有 key 时才参与规划**：`execute` / `full` / `download` / 重训与 `plan` 共用
  `analyzer.Planner`（T05 起），配置了 key 才会调用模型；无 key 或预算用尽时降级到规则，
  并记录 `planning.source` / `llm_error` / `llm_rounds`。`replay` 永远不调用模型。
  `execute` 与 `full` 都接受已校验的 `--plan <json>`（仅上传次序表）；`full` 一次跑完
  上传 + 下载 + 哈希，不必再用 `--mode download --artifact-id` 补一步。
- **回放下载不做一次性链接的二次探测**：Step6 训练下载会在下载后再访问分享页；
  回放下载只做本次文件校验，链接条件以训练阶段记录为准。
- **回放不再「修表」**：状态回写只刷新已验证版本，`generated`/`stale` 不会被回放晋级；
  需要晋级只能走 full 训练或显式重训（带哈希校验）。
- **只做整文件校验**：没有断点续传、没有大文件流式哈希。
- **P2P 离线可用性未验证**：`p2p_sender_online` 的链接在发送方离线后是否还能下载，不自动断言。
- **真实站点覆盖有限**：完整训练+回放只在 hostize.com 实测；其它站点行为未知。
- **改名不影响判定**：以字节与哈希为准；站点转码/加水印会被判 `HASH_MISMATCH`（正确结果）。
- **账号/验证码/付费只记录**：不登录、不绕验证码、不代付。
- **`save_to` 只允许 `DOWNLOAD_DIR`**：规划校验会拒绝其它取值（T05/F03 起），
  手写 JSON 也不能把文件写到任意绝对路径；要改落盘位置请改运行变量，不要改计划里的字面量。
- **批量并发默认串行**：`--concurrency` 可调到 8，但每个任务要独立会话，站点侧可能有速率限制；
  默认仍为 1，避免对公网站点突发压力。
- **批量新批次默认只跑 5 个样本**：未给 `--limit` 时如此，避免把整张清单当成本轮任务。
- **批量规划项没有独立 runs 记录**：plan 本身不产生 run，追溯靠 `service_id`、次序表版本与
  批次摘要；`full` 的每个阶段都有 `upload_run_id` / `download_run_id`。

## 15. 批量训练与检查点（Step8 第一阶段）

`batch.py` 负责选择、逐站执行与恢复；`batches` / `batch_items` 保存检查点。

**流程**：选择站点 → 建批次/恢复 → 逐站执行 → 每阶段写 `batch_checkpoint.json` →
结束写 `batch_summary.json`。

| 环节 | 规则 |
| --- | --- |
| 选择 | 单站 `--url`、指定列表 `--only/--only-file`、上限 `--limit`（新批次默认 5）、`--only-failed`、`--skip-recent N` 天 |
| 隔离 | 单站异常捕获为 `UNEXPECTED_ERROR`，继续下一站；`KeyboardInterrupt` 保留当前项 `running`，批次标 `interrupted` |
| 重试 | 仅 `NETWORK_ERROR` / `TIMEOUT` / `EXECUTION_ERROR` / `UNEXPECTED_ERROR` 有限重试；账号、验证码、付费、无入口、定位失败、哈希不符不重试 |
| 检查点 | `plan` 成功后写 `planned`；`full` 在上传成功后**先写 `uploaded` + artifact/share_url**，下载成功再写 `downloaded` |
| 恢复 | 默认跳过 `planned`/`downloaded`；`--force` 才重跑。`uploaded`/`running` 且有 artifact 时，先用新上下文核验分享链接 |
| 复用/重传 | 链接可达且有文件线索 → 直接下载，不新建 artifact；404/410/无文件线索 → 重新上传，新 artifact 的 note 写「批次恢复重新上传：原因」，旧 artifact 保留 |
| 历史保护 | 批次项只更新检查点；同站历史 `sequences`/`artifacts` 不删除、不覆盖；重复规划相同步骤返回 `unchanged` |
| 追溯 | `batch_items` 记 `service_id`、`upload_run_id`、`download_run_id`、`artifact_id`、`share_url`；摘要与检查点同目录 |
| 目录 | 恢复必须使用创建批次时的 `--output-dir`；换目录会直接报错，避免检查点、证据与数据库分裂 |

**实测（本地样例站点）**：

- 3 站批量规划：2 站 `planned`，死链站 `failed` 且 `attempts=2`；批次 `partial`，检查点与摘要落盘。
- `--only-failed` 新建批次只含失败站；前一批 3 项与已有 `sequences` 均未变化。
- 假 worker 中断：第 1 项 `planned`、第 2 项 `running`、第 3 项 `pending`；恢复后 3 项全部 `planned`。
- 上传成功但下载前中断：恢复直接复用 `uploaded` 的 artifact，artifact 数量不变。
- 旧分享链接 410：恢复重新上传，新 artifact note 带原因，旧 artifact 仍可查。
- 哈希失败只记 `failed`，不计 `downloaded`。

**第一阶段边界**：本节的实测是 Step8-1 的结果（固定串行、无统计报表）。
日志脱敏、完整统计、模型预算与有限并发已在 §16 补齐；回归测试见 §17。

## 16. Step8 第二阶段：日志、统计、预算与并发

第一阶段解决「跑得完、能恢复」；第二阶段解决「跑完看得清、算得准、不烧额度」。

**结构化日志**（`runlog.py`）

- 行格式固定为 `时间：模块：run_id：service_id：阶段：状态：关键信息`，同时写 `.log`
  与 `.jsonl`，默认落在该批次的 `run_dir/batch.log`；
- 写盘前统一脱敏：`sk-*`、`Bearer`、`api_key=/token=/cookie=/password=`、
  以及**自由文本里的完整 URL**（只保留 scheme + host，分享 token 在路径里也一并抹掉）；
- 完整链接仍只保存在 `runs` / `artifacts` / 证据目录中，日志不复制；
- 日志写失败只告警一次，不中断训练。

**统计口径**（`stats.py`）：每个指标都带 `unit / numerator / denominator / ratio / note`。

| 指标 | 单位 | 分母 | 判定 |
| --- | --- | --- | --- |
| 有效输入 | URL | — | 清单去重后的有效条目 |
| 本批范围 | 站点 | 有效输入 | 写入 `batch_items` 的站点（选中 + 主动跳过） |
| 已尝试 | 站点 | 本批范围 | `attempts > 0` |
| 计划生成 | 站点 | 已尝试 | 状态 `planned`，或存在上传 run / 计划步骤 |
| 上传完成 | 站点 | 已尝试 | 有分享链接且写入 `artifact` |
| 下载哈希通过 | 站点 | 上传完成 | `download_sha256 == sha256_original` |
| 独立回放通过 | 站点 | 已尝试 | 批次开始后 `replay_upload` 与 `replay_download` 均成功 |
| 失败 / 阻塞 / 跳过 | 站点 | 已尝试 / 本批范围 | 终态 `failed` / `blocked` / `skipped` |
| 未处理 | 站点 | 有效输入 | `pending/running` + 因 `--limit` 未纳入 |

另有 `by_language`、`by_generation_source`（rule/llm）、`by_error_code`、`by_domain` 拆分，
以及耗时（墙钟、单项合计/均值）与模型调用次数。**成本固定写 `unknown`**：
没有账单接口时不用 token 数估算成金额。

**模型预算**（`budget.py`）：`--llm-max-calls` / `LLM_MAX_CALLS`，0 表示不限。
超限时 `analyzer.make_llm_call` 抛 `ModelBudgetExceeded`，`_try_llm` 捕获后降级到规则，
原因写进计划的 `llm_error`，批次不中断。预算用量在批次结束时回填 `batches.options.llm_budget`。

**有限并发**：`--concurrency 1-8`，默认 1。并发时每个任务由 `worker_factory()` 创建
**独立 `SessionManager`**，结束时一定关闭；检查点与批次项写入加锁，单站异常仍被隔离。
模型调用计数是进程级共享的，多线程下 `detail.llm_calls` 按站点 delta 记录，只作参考。

**实测（2026-12-04）**：

- `python -m training.tests.check_stats`：10/10 通过（脱敏含 8 种边界形态、格式、预算、并发隔离、统计口径、摘要 run 字段、CLI 重算）。
- 3 站批量规划、`--concurrency 2`：3 站 `planned`，耗时约 12s（串行约 30s），
  批次 `completed`，`batch_stats.json` 与日志落盘。
- hostize 单站 `--mode full --batch`：上传+下载哈希通过，端到端 1/1。
- `--mode stats --resume <batch>` 从库重算，与批次摘要数字一致；`in_scope=3`、
  `unprocessed=153（上限未纳入）` 能对上 156 条有效输入。

## 17. 自动化回归测试（verify_all）

`training/verify_all.py` 是一个独立于训练流程的验收程序：读**网址清单**与**库内次序表**，
逐条真实回放并判断「操作是否按要求完成」。

**每个 URL 固定 8 项检查**：

1. `service_in_db` — 清单 URL 在序列库中有对应服务；
2. `sequence_upload_verified` / 3. `sequence_download_verified` — 当前版本存在且为 `verified`、结构校验通过；
4. `replay_upload_succeeded` — 按上传次序表回放成功；
5. `share_link_verified` — 新链接在无 Cookie 上下文可达且看到文件线索；
6. `replay_download_succeeded` — 按下载次序表回放成功；
7. `hash_match` — 下载文件字节数与 SHA-256 与原文件一致；
8. `db_runs_recorded` — 两个 run 在库中为 `succeeded`，证据目录非空。

**统计口径**：

- 总体成功率 = 通过用例数 ÷ **已执行**用例数（跳过项不进分母；`--repeat` 的重试计入分母）；
- 覆盖率 = **已执行的独立 URL 数** ÷ 清单 URL 数（`--repeat` 不重复计数，最高 1.0）；
- 分网址成功率 = 该网址通过检查项 ÷ **已执行检查项**（未执行项既不算通过也不算失败，
  如离线时的网络检查、跳过站点）；CSV / JSON / Markdown 三处共用同一分母；
- 序列通过率 = 通过的序列 ÷ 已执行序列（上传、下载各算一条，单独一张明细表）。

**退出码与状态**（`F07`）：

| 状态 | 条件 | 退出码 |
| --- | --- | --- |
| `passed` | 有通过、无失败、无阻塞、无跳过 | 0 |
| `incomplete`（允许跳过） | 有通过、无失败，但有跳过 | 0（报告状态为 incomplete，不报 passed） |
| `incomplete`（未充分测试） | 没有执行任何用例 / 没有通过 / 存在阻塞 | 8 |
| `failed` | 存在失败用例 | 7 |
| 输入不可用 | 清单/数据库无法使用 | 3 |

因此 `--offline`（不执行真实回放）**不会返回 0**：它是结构预检，不是验收结论。

**可复现性与源库保护**：用例按（来源行号, URL）固定排序；测试文件由 `seed + 用例键 + 重复序号`
生成、不含时间戳，重跑字节与 SHA-256 相同；报告记录清单/数据库指纹、完整命令、种子、
每个用例的 run_id 与文件哈希。

- **离线**只读打开源库并校验已有 schema，不建表、不迁移、不写 `schema_meta`（源库字节不变）；
  缺表时返回 3 并提示先在线运行或显式迁移。
- **在线**默认用 SQLite backup API 生成工作副本 `runs/<id>/db_snapshot.sqlite`，
  回放产生的 `runs`/`artifacts` 只写副本，源库保持只读；报告同时记录源库指纹与快照路径。

```bash
# 静态检查（不联网）：确认次序表结构与状态
python -m training.verify_all --offline --db training/output/_acceptance/live_full/training.db

# 真实执行：逐条回放并校验哈希
python -m training.verify_all --db training/output/_acceptance/live_full/training.db \
    --nav-timeout 30 --link-timeout 45 --download-timeout 80

# 只测指定站点 / 重复 2 次看稳定性
python -m training.verify_all --db <db> --only hostize.com --repeat 2
```

**实测（2026-12-04）**：

| 运行 | 范围 | 结果 |
| --- | --- | --- |
| live1 | hostize 单站 | 8/8 通过，27.1s，分享链接与哈希均新生成 |
| live2 | hostize 单站（紧接着重跑） | 失败：`Page.goto Timeout 12000ms`；报告如实记 `NETWORK_ERROR`，未伪造通过 |
| live3 | hostize 单站（`--nav-timeout 30`） | 8/8 通过；probe SHA-256 与 live1 完全相同 |
| fullscope | 清单 156 URL | 执行 1、通过 1、跳过 155（`NO_SERVICE_IN_DB`）；覆盖率 0.6% |

三次运行的 probe 文件名与 SHA-256 一致（`verifyprobe-20fe59a55727.txt` /
`61c9c0a2…`），说明测试输入可复现；live2 的失败说明**公网可达性本身不可复现**，
报告保留原始错误而不是反复重试到成功。

> 2026-12-05（T03）：上表的旧报告使用修复前的口径（覆盖率/分母/退出码）。
> 修复后 fullscope 这类「1 执行 + 155 跳过」会返回 0 但状态标 `incomplete`；
> `--repeat 2` 的覆盖率不再变成 200%；离线不再改动源库。
> 新旧报告不要混用数字。

**边界**：只有库里有 `verified` 双次序表的站点能进入真实执行；其余标 `skipped` 并写原因，
不会被算成通过，也不会被悄悄训练。回归测试不做重训（重训走 `--mode plan/full` 或
`--mode replay --retrain-on-failure`）。

## 18. 与 Step9 的衔接

- 保存时间验证需要「不消耗下载次数」的查询手段，可复用 `observations` 与 `artifacts`，
  新增 `check_due_retention(now)` 领取到期项；本阶段不注册系统级定时任务。
- `stats.py` 的指标结构（`value/unit/numerator/denominator`）可直接复用到 Step11 汇总导出。
- 批量统计已能按语言、错误码、生成来源拆分；Step11 只需追加国家/保存策略维度。

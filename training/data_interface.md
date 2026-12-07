# 训练数据接口（schema_version = 2）

本文件是 `training/` 的数据契约，对应 `training/models.py` 与 `training/store.py`。
Step3 及以后的浏览器、执行器、回放、批量、评估模块**只允许通过这里的字段读写数据**。
改字段的流程：先改本文件 → 再改 `models.py` / `store.py` → 跑迁移 → 更新本文示例。

当前实现状态：契约与存储、迁移、导出（Step2）、会话浏览器（Step3）、规划与校验（Step4）、
真实上传（Step5）、下载与哈希校验（Step6）、回放与统一实际传输（Step7）、
批量训练与检查点恢复（Step8 第一阶段）均已完成；日志脱敏与完整统计属于第二阶段。
库里出现 `verified` 只有一种原因：真实上传并下载、字节数与 SHA-256 都核对通过。
`generated` 只是候选，`stale` 表示曾经通过但当前失效（`is_current=0`，行与证据保留）。

---

## 1. 数据总览

| 表 | 作用 | 关键点 |
| --- | --- | --- |
| `services` | 一个可上传下载的服务入口 | `service_id` 由入口 URL 哈希得到，重复导入不新增 |
| `sequences` | 可复用的操作次序表（上传/下载） | 按 `version` 多版本保存，`is_current` 唯一 |
| `runs` | 一次规划/上传/下载/回放的执行记录 | 真实链接、阶段、终态、错误码 |
| `artifacts` | 某次运行的测试文件 | 原始哈希、分享落地页、最终文件 URL、下载哈希 |
| `observations` | 地理、保存时间、安全等后续观测 | 每类观测一行，带证据与方法 |
| `batches` | 一次批量训练/恢复 | 模式、状态、输入、选项、批次目录 |
| `batch_items` | 批次内每个站点的检查点 | 逐站状态、阶段、尝试次数、run/artifact/链接 |
| `schema_meta` | 迁移与契约版本 | `schema_version`、`migrated_from_step1_at` |

关系：`services 1—n sequences`、`services 1—n runs`、`runs 1—n artifacts`、
`services/artifacts 1—n observations`。

---

## 2. 表字段

### 2.1 `services`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `service_id` | TEXT PK | `srv_` + 入口 URL 的 sha1 前 12 位，稳定不变 |
| `entry_url` | TEXT UNIQUE | 规范化后的入口 URL（规则见 `training/README.md` §6） |
| `domain` | TEXT | 清单里的域名；缺失时取入口 URL 主机名 |
| `source` | TEXT | 来源，如 `screening:网址筛查_可用清单结果.xlsx#可用清单(去重156)#row2` |
| `search_keyword` | TEXT | 采集时使用的搜索关键词（有则记，不推断） |
| `language` | TEXT | 页面语言（Step4 填写，未知留空） |
| `language_evidence` | TEXT | 语言判断依据（如 `html[lang]=ru`） |
| `ip` / `country` | TEXT | 筛查数据里的 IP/国家，**原样保留**，未知留空 |
| `geo_source` / `geo_collected_at` | TEXT | 上述地理信息的来源与采集时间；清单未提供时为空的，不伪造成实测 |
| `notes` | TEXT | 人工合并来源等备注 |
| `created_at` | TEXT | 首次入库时间（ISO 8601，秒精度） |
| `last_verified_at` | TEXT | 最近一次通过真实校验的时间；只有 `mark_sequence_verified` 会写 |

### 2.2 `sequences`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `sequence_id` | TEXT PK | `seq_<service 哈希 10 位>_<upload|download>_v<版本>` |
| `service_id` | TEXT FK | 指向 `services.service_id` |
| `seq_type` | TEXT | `upload` / `download` |
| `version` | INT | 同服务同类型内从 1 递增 |
| `schema_version` | INT | 当前为 2；只接受受支持版本，999/1 等未知版本在解析、加载、执行、入库时一律拒绝 |
| `steps_json` | TEXT | 完整的 `OperationSequence.to_dict()`，见 §4 |
| `source` | TEXT | `rule` / `llm` / `manual` / `legacy_migration` |
| `status` | TEXT | `generated` / `verified` / `stale` |
| `is_current` | INT | 1 = 当前使用的版本；每 (service, seq_type) 最多一条 |
| `created_at` | TEXT | 版本生成时间 |
| `verified_at` | TEXT | 首次通过真实校验的时间（置一次，不随后续复跑变化） |
| `last_passed_at` | TEXT | 最近一次通过真实校验的时间 |
| `legacy_success` | INT | **仅审计用**：Step1 旧库的 `success` 原值，禁止当作成功依据 |
| `note` | TEXT | 规划备注、迁移说明、失效原因等 |

唯一索引：`(service_id, seq_type, version)`，以及 `is_current=1` 的部分唯一索引。

### 2.3 `runs`

| 字段 | 说明 |
| --- | --- |
| `run_id` | `run_<yyyymmdd-HHMMSS>_<6位随机>` |
| `service_id` | 可为空（如批量汇总运行） |
| `mode` | `plan` / `upload` / `download` / `replay_upload` / `replay_download` / `retrain_upload` / `retrain_download` / `retention_check` … |
| `seq_type`、`sequence_id`、`sequence_version` | 本次使用的次序表版本；无则空 |
| `started_at` / `finished_at` | 起止时间 |
| `phase` | 当前/最后阶段：`load` / `navigate` / `upload` / `extract_link` / `download` / `verify` … |
| `status` | `pending` / `running` / `succeeded` / `failed` / `blocked` / `skipped`（前两个仅执行中） |
| `error_code` | 见 §6，成功时为空 |
| `error_message` | 人读错误摘要（截断 500 字） |
| `evidence_dir` | 截图、下载文件、日志目录 |

### 2.4 `artifacts`

| 字段 | 说明 |
| --- | --- |
| `artifact_id` | `art_<时间戳>_<6位随机>` |
| `run_id` / `service_id` | 归属 |
| `filename` / `size_bytes` / `sha256_original` | 测试文件本身的信息 |
| `uploaded_at` | 上传完成时间 |
| `share_url` | **分享落地页** URL（给人点开的那个） |
| `file_url` | **最终文件请求** URL，可能短期有效或绑定会话，不能当长期链接 |
| `download_path` / `download_sha256` / `downloaded_at` | 下载落盘与校验结果 |
| `storage_policy` | `anonymous_hosted` / `p2p_sender_online` / `requires_auth` / `captcha_required` / `payment_required` / `unknown`；默认空=未判定 |
| `note` | 备注 |

> `share_url` 与 `file_url` 必须分开存：前者是业务语义上的分享地址，后者可能是带 token 的临时直链，
> 混用会导致「链接还能打开」被误当成「文件仍然保存」。

### 2.5 `observations`

| 字段 | 说明 |
| --- | --- |
| `observation_id` | 自增 |
| `service_id` / `artifact_id` | 至少一个非空（服务级或文件级） |
| `kind` | `geo` / `retention` / `security` / `language` / `upload_evidence` / `download_policy` / `replay_result` / `other` |
| `observed_at` | 观测时间 |
| `result` | JSON 字符串（结构化结果，未观测项如实写 `null`/`unknown`） |
| `evidence_path` | 证据文件 |
| `method` | 采集方法（如 `dns_resolve`、`page_text`、`hash_compare`） |
| `note` | 备注 |

---

### 2.6 `batches`（Step8 第一阶段）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `batch_id` | TEXT PK | `batch_<时间>-<4位>` |
| `mode` | TEXT | 目前 `plan` / `full` |
| `status` | TEXT | `running` / `completed` / `partial` / `interrupted` / `failed` |
| `input_file` / `sheet` | TEXT | 本轮输入来源 |
| `options_json` | TEXT | 选择条件、重试、间隔等，JSON |
| `run_dir` | TEXT | 批次目录；恢复时沿用，检查点与摘要都在这里 |
| `created_at` / `updated_at` / `finished_at` | TEXT | 时间 |
| `note` | TEXT | 收尾说明 |

### 2.7 `batch_items`（Step8 第一阶段）

主键 `(batch_id, entry_url)`；同一批次内一个站点一行。

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `entry_url` | TEXT | 规范化入口 URL（与 `services.entry_url` 一致） |
| `service_id` | TEXT | 首次成功后写入；恢复时可直接用 |
| `source_row` / `domain` | INTEGER / TEXT | 来源行号与域名 |
| `status` | TEXT | `pending` / `running` / `planned` / `uploaded` / `downloaded` / `failed` / `blocked` / `skipped` |
| `stage` | TEXT | 最后完成/失败的阶段：`plan` / `upload` / `download` / `reuse` / `filter` / `start` |
| `attempts` | INTEGER | 累计尝试次数（跨恢复累加） |
| `upload_run_id` / `download_run_id` | TEXT | 对应 `runs.run_id`，可追溯到单次证据 |
| `artifact_id` / `share_url` | TEXT | 本次使用的测试文件与分享链接 |
| `error_code` / `error` | TEXT | 机器码与摘要 |
| `detail_json` | TEXT | 复用/重传原因、语言、下载状态等 |
| `started_at` / `updated_at` / `finished_at` | TEXT | 时间 |

**状态规则**

- `planned` 只表示规划完成；`downloaded` 才表示下载且哈希通过。
- `uploaded` 是「上传完成、下载未完成」的中间检查点；恢复时先核验 `share_url`，
  可复用就继续下载，不可复用才重新上传并新建 artifact。
- `failed` / `blocked` 不自动重试；`blocked` 包括需要账号、验证码、付费、无上传入口等。
- `skipped` 目前用于 `--skip-recent`（`error_code=RECENTLY_VERIFIED`）。
- 批次项不会因为恢复而删除；同一 `(batch_id, entry_url)` 只更新检查点。

---

## 3. 动作（白名单，共 10 种）

| 动作 | 必填 | 说明 |
| --- | --- | --- |
| `navigate` | `value` | 打开 URL，可为 `<ENTRY_URL>` / `<SHARE_URL>` |
| `upload_file` | `selector`、`value` | 选择文件上传，`value` 固定 `<TEST_FILE>`；**不再用 `fill`** |
| `fill` | `selector`、`value` | 普通文本输入 |
| `click` | `selector` | 点击 |
| `select` | `selector`、`value` | 下拉选择 |
| `check` | `selector` | 勾选；`params.desired=false` 表示取消勾选 |
| `wait` | `timeout_ms` | 无条件等待，上限即 `timeout_ms` |
| `extract_link` | `value` | 提取链接到变量；`value` 必须是变量名（如 `SHARE_URL`） |
| `download` | `selector` 或 `value` | 触发下载；有 `selector` 时必须命中 `download_trigger` 语义控件；无 `selector` 时 **`value` 必须是变量占位符**（如 `<SHARE_URL>`），不接受 `http://...` 字面直链；`params.save_to` 只允许省略或 `DOWNLOAD_DIR`（本次运行的独立目录），绝对路径、`..`、其他变量和子目录都会被拒绝 |
| `verify` | `expected` | 只做校验，不操作页面 |

`params` 只接受下列键，其他键一律判为非法：
`upload_file: multiple`、`check: desired`、`extract_link: sources / exclude_patterns`、
`download: save_to`。其余动作用空对象。

`save_to` 在**契约层**（`models.problems`）、**规划层**（`plan_validator`）和
**执行层**（`executor._save_dir_for`）三处都会校验：任何越界写法直接判计划非法，
不会等到下载时才失败。需要子目录时应在运行目录内由执行器创建，而不是让次序表指定路径。

---

## 4. 次序表 JSON 结构

```json
{
  "schema_version": 2,
  "sequence_id": "seq_xxx_upload_v1",
  "service_id": "srv_xxx",
  "site_url": "https://www.example.com",
  "domain": "example.com",
  "seq_type": "upload",
  "version": 1,
  "source": "rule",
  "status": "generated",
  "variables": ["ENTRY_URL", "TEST_FILE", "SHARE_URL"],
  "created_at": "2026-11-29T22:40:00",
  "verified_at": "",
  "last_passed_at": "",
  "note": "",
  "steps": [
    {
      "step": 1,
      "action": "navigate",
      "control_name": "上传首页",
      "selector": "",
      "selector_kind": "css",
      "frame": "",
      "value": "<ENTRY_URL>",
      "params": {},
      "expected": {
        "type": "element_visible",
        "target": "input[type=file]",
        "value": "",
        "timeout_ms": 15000,
        "optional": false
      },
      "timeout_ms": 15000,
      "note": "打开首页"
    }
  ]
}
```

字段约束：

- `step` 必须从 1 连续递增；
- `action` 必须在 §3 白名单内，且必填字段齐全；
- `selector_kind` ∈ `css` / `xpath`；`frame` 是 iframe 选择器链（`#up-frame >> #inner`），空表示主文档；
- `timeout_ms` ∈ [0, 180000]；`wait` 动作必须 > 0；
- 所有 `<VAR>` 必须同时出现在 `variables` 与 §7 的已知变量表中；
- `status` ∈ `generated` / `verified` / `stale`；
- 校验入口：`models.validate_sequence(seq)` 返回问题列表（空 = 通过），
  `store.save_sequence()` 校验失败会抛 `PlanValidationError`，**脏计划不会入库**。

---

## 5. 条件（`expected`，机器可判定）

统一形状：`{type, target, value, timeout_ms, optional}`，不同类型要求不同字段。

| 条件类型 | 必填 | 含义 |
| --- | --- | --- |
| `url_changed` | — | 当前 URL 与进入本步前不同 |
| `url_matches` | `value` | 当前 URL 匹配正则 |
| `element_visible` | `target` | 选择器命中且可见 |
| `element_hidden` | `target` | 选择器不可见 |
| `element_enabled` | `target` | 可见且未 disabled |
| `text_visible` | `value` | 页面可见文本包含该串 |
| `text_absent` | `value` | 页面可见文本不含该串 |
| `link_found` | `target` | 该变量已被 `extract_link` 写入且非空 |
| `value_equals` | `target`、`value` | 控件值等于期望值（如只读输入框里的分享链接） |
| `download_started` | — | 浏览器触发下载事件（必须监听在动作之前注册） |
| `file_exists` | `value` | 落盘文件存在（值可含 `<DOWNLOADED_FILE>`） |
| `hash_matches` | `value` | 文件 SHA-256 等于 `<ORIGINAL_SHA256>` 或字面量 |

执行器遇到未知 `type` 必须报错，不得静默跳过；`optional=true` 只记录结果，不影响终态。

**禁止**：条件里出现 Python/JS/shell 片段或任意表达式，`value` 只能是字面量、正则或占位符。

---

## 6. 状态与错误码

### 次序表 `status`

| 值 | 含义 | 谁可以写 |
| --- | --- | --- |
| `generated` | 已生成，未做真实传输校验 | 规划（Step4）、迁移 |
| `verified` | 真实上传/下载完成且哈希一致 | 只有 `store.mark_sequence_verified()`，由 Step6/Step7 在哈希通过后调用 |
| `stale` | 曾通过、当前失效（同时 `is_current=0`） | `store.mark_sequence_stale()`，回放定位/动作/校验失败时调用 |

规则：

1. **生成不等于验证**。Step1 旧库的 `success` 全部为 0，迁移后一律 `generated`，
   旧值存在 `legacy_success`，任何统计都不能把它当成功。
2. 新生成的 `generated` 版本遇到当前 `verified` 版本时，只能作为候选保存（`is_current=0`），
   已验证版本继续 `is_current=1`；需要切换必须显式调用 `mark_sequence_verified()`。
3. 相同步骤重复生成不会新增版本（返回 `unchanged`）。
4. 回放失败标 `stale` 时**不删除**行、步骤与历史证据，只把 `is_current` 置 0；
   随机候选池与默认回放都不会再取到它。
5. 重训生成的新版本先为 `generated`；只有重新完成上传+下载哈希校验后，
   `mark_sequence_verified()` 才把它置为 `verified, is_current=1`，旧 `stale` 版本继续留档。

### 批次 `status`

`running` / `completed` / `partial` / `interrupted` / `failed`。

- 全部项完成（`planned`/`downloaded`/`skipped`）→ `completed`；
- 有 `failed` / `blocked` / `pending` / `running` → `partial`；
- 进程中断 → `interrupted`，当前项保持 `running`，恢复时按「结果不明」处理。

### 运行 `status`

`succeeded` / `failed` / `blocked` / `skipped` 为终态；`pending` / `running` 仅执行中。
失败原因写在 `error_code`，不要把 `failed` 细分成新状态。

### 错误码

`NO_UPLOAD_ENTRY`、`NO_DOWNLOAD_ENTRY`、`LINK_NOT_FOUND`、`SHARE_LINK_NOT_VERIFIED`、
`SHARE_LINK_UNREACHABLE`、`LINK_CONSUMED`、`MISSING_ARTIFACT`、`INVALID_FILE`、
`SIZE_MISMATCH`、`HASH_MISMATCH`、`AUTH_REQUIRED`、`CAPTCHA_REQUIRED`、`PAYMENT_REQUIRED`、
`TIMEOUT`、`NETWORK_ERROR`、`INVALID_PLAN`、`ACTION_INVALID`、`LOCATOR_NOT_FOUND`、
`LOCATOR_AMBIGUOUS`、`MISSING_VARIABLE`、`EXECUTION_ERROR`、`LLM_ERROR`、
`SEQUENCE_NOT_VERIFIED`、`NO_REPLAY_CANDIDATE`、`REPLAY_SAME_FILE`、`REPLAY_REUSED_LINK`。

其中执行器（Step5/Step6）会用到的几个：

| 错误码 | 触发条件 |
| --- | --- |
| `LINK_NOT_FOUND` | 上传动作完成，但超时仍没有可信的分享链接（不会拿导航链接凑数） |
| `SHARE_LINK_NOT_VERIFIED` | 链接提取到了，但新上下文打不开、或页面上看不到文件名/下载入口 |
| `ACTION_INVALID` | 动作参数不合法：navigate 非 HTTP(S)、测试文件不存在、缺 selector |
| `LOCATOR_AMBIGUOUS` | 动作前预检命中多个元素，拒绝执行 |
| `MISSING_VARIABLE` | 步骤里的 `<VAR>` 在执行时没有值 |
| `PAYMENT_REQUIRED` | 页面明确要求付费才能上传/下载 |
| `NO_DOWNLOAD_ENTRY` | 分享页上没有可点击的真实下载入口 |
| `SHARE_LINK_UNREACHABLE` | 分享页 HTTP 4xx/5xx（除 404/410）或导航失败 |
| `LINK_CONSUMED` | 分享页返回 404/410：一次性链接已被消耗或已过期 |
| `MISSING_ARTIFACT` | 没有分享链接或没有原始 SHA-256，无法发起可校验的下载 |
| `INVALID_FILE` | 落盘为空/不存在，或内容是 HTML 错误页且哈希不符（合法 HTML 原文件按哈希通过，见 §16） |
| `SIZE_MISMATCH` | 字节数与原文件不一致 |
| `HASH_MISMATCH` | SHA-256 与原文件不一致（改名不影响，哈希优先） |
| `SEQUENCE_NOT_VERIFIED` | 要回放的次序表不存在，或状态不是 `verified` |
| `NO_REPLAY_CANDIDATE` | 随机实际传输没有满足条件的候选（不会退回整张清单） |
| `REPLAY_SAME_FILE` | 回放测试文件与训练基线字节完全相同 |
| `REPLAY_REUSED_LINK` | 回放得到与训练相同的分享链接，不能证明是新文件的新传输 |

---

## 7. 运行变量

次序表里**只存占位符**；真实值在某次 `runs` / `artifacts` 记录中。
`models.render(text, variables)` 做替换，缺变量抛 `MissingVariableError`，不会静默留空。

| 变量 | 由谁提供 | 说明 |
| --- | --- | --- |
| `<TEST_FILE>` | 执行器（Step5） | 本次测试文件绝对路径，文件名含唯一标识。缺省自动生成；给了 `--test-file` 则用指定文件 |
| `<SHARE_URL>` | 上传执行结果 | 分享**落地页** URL |
| `<DOWNLOAD_DIR>` | 执行器 | 本次运行的独立下载目录 `<run>/downloads/<domain>/`，防止复用历史文件造成假成功 |
| `<ORIGINAL_SHA256>` | 测试文件（`artifacts.sha256_original`） | 原始 SHA-256；下载校验的唯一依据 |
| `<ENTRY_URL>` | `services.entry_url` | 服务入口 |
| `<DOWNLOADED_FILE>` | 下载执行结果 | 本次下载的落盘绝对路径（执行器在 `download` 动作后写入） |
| `<RUN_ID>` / `<SERVICE_ID>` / `<ARTIFACT_ID>` | 执行器 | 追溯用 |

---

## 7.1 版本兼容（F10）

- `SUPPORTED_SCHEMA_VERSIONS` 只包含当前版本（2）。`schema_version` 不是可忽略的元数据，
  它决定字段与动作语义，未知版本必须拒绝。
- 拒绝发生在四层：`OperationSequence.from_dict/from_json` 抛 `UnsupportedSchemaVersion`；
  `problems()`/`validate_sequence()` 返回版本问题；`_row_to_sequence` 比对库列与 JSON 体后抛
  `PlanValidationError`；`execute_sequence`、`save_sequence`、回放加载在动作前再校验一次。
- 旧格式（Step1 无 `schema_version` 的 JSON）由迁移函数显式转换后写入 v2，不依赖“按 v2 猜”。
  需要支持新版本时，必须先加显式迁移与测试，不能直接放宽 `problems()`。

## 8. 迁移（Step1 旧库 → v2）

`store.init_db()` 可重复执行，第二次不会再插入数据。

1. **先备份**：`output/backups/training-pre-step2-migration-<时间戳>.db`（`shutil.copy2` 逐字节复制；
   迁移前连接尚未写入任何东西，字节复制即得到一致快照）。
2. 旧 `services` / `sequences` 改名为 `services_legacy_step1` / `sequences_legacy_step1`，
   **不删除**，仅作审计；代码不再读取它们。
3. 旧服务按 `url` 生成稳定 `service_id`，`source` 记为 `legacy:services_legacy_step1#id=<旧id>`。
4. 旧次序表转成 v2，`version=1`、`status=generated`、`is_current=1`、`legacy_success=<旧值>`，
   `source=legacy_migration`，`note` 写明「未执行真实传输，按未验证处理」。
5. 动作转换（只在确实能判定的情况下做）：
   - `fill` 且 `value` 含 `<TEST_FILE>` → `upload_file`；
   - `navigate` 无目标地址 → `value=<ENTRY_URL>`；
   - 无条件的 `verify` → `expected={type:hash_matches, value:<ORIGINAL_SHA256>}`；
   - `wait_ms` → `timeout_ms`。
6. **空步骤的旧次序表不迁移**（不是可执行计划），只保留在 legacy 表，计入 `sequences_empty`。
7. 迁移在单个事务内完成，失败整体回滚；`schema_meta` 记录 `schema_version=2` 与迁移时间。

实测结果（本机 `training/output/training.db` 副本）：服务 8 → 8、次序表 16 → 9
（7 条空上传计划未迁移）、全部 `generated`、`legacy_success` 全为 0；再次运行无新增。

---

## 9. 示例：一份上传次序表

```json
{
  "schema_version": 2,
  "sequence_id": "seq_5a8c1f70d2_upload_v3",
  "service_id": "srv_9d3b1c07a4e2",
  "site_url": "https://www.example-share.com",
  "domain": "example-share.com",
  "seq_type": "upload",
  "version": 3,
  "source": "rule",
  "status": "generated",
  "variables": ["ENTRY_URL", "TEST_FILE", "SHARE_URL"],
  "created_at": "2026-11-29T22:40:00",
  "verified_at": "",
  "last_passed_at": "",
  "note": "示例数据，用于说明字段；未在真实站点验证",
  "steps": [
    {
      "step": 1,
      "action": "navigate",
      "control_name": "上传首页",
      "selector": "",
      "selector_kind": "css",
      "frame": "",
      "value": "<ENTRY_URL>",
      "params": {},
      "expected": {"type": "element_visible", "target": "input[type=file]", "value": "", "timeout_ms": 15000, "optional": false},
      "timeout_ms": 15000,
      "note": "打开上传首页并等待文件框出现"
    },
    {
      "step": 2,
      "action": "upload_file",
      "control_name": "选择文件",
      "selector": "input[type=file]",
      "selector_kind": "css",
      "frame": "",
      "value": "<TEST_FILE>",
      "params": {"multiple": false},
      "expected": {"type": "text_visible", "value": "test-upload", "timeout_ms": 30000, "optional": false},
      "timeout_ms": 30000,
      "note": "选中测试文件，等待文件名显示"
    },
    {
      "step": 3,
      "action": "click",
      "control_name": "上传",
      "selector": "button#upload",
      "selector_kind": "css",
      "frame": "",
      "value": "",
      "params": {},
      "expected": {"type": "element_visible", "target": "input#share-link", "value": "", "timeout_ms": 60000, "optional": false},
      "timeout_ms": 60000,
      "note": "提交后等待分享链接区域出现"
    },
    {
      "step": 4,
      "action": "extract_link",
      "control_name": "分享链接输入框",
      "selector": "input#share-link",
      "selector_kind": "css",
      "frame": "",
      "value": "SHARE_URL",
      "params": {
        "sources": ["input_value", "href", "text"],
        "exclude_patterns": ["^javascript:", "^blob:", "/help/", "/ad/"]
      },
      "expected": {"type": "link_found", "target": "SHARE_URL", "value": "", "timeout_ms": 5000, "optional": false},
      "timeout_ms": 5000,
      "note": "提取分享落地页 URL，排除首页与广告链接"
    }
  ]
}
```

四列表导出（`to_markdown()`/`--mode export` 同时产出）：

| 步骤 | 目标控件 | 操作 | 预期结果 |
| --- | --- | --- | --- |
| 1 | 上传首页 | 打开 <ENTRY_URL> | 元素可见：input[type=file] |
| 2 | 选择文件 | 选择文件 <TEST_FILE> | 页面出现文本：test-upload |
| 3 | 上传 | 点击 | 元素可见：input#share-link |
| 4 | 分享链接输入框 | 提取链接 → SHARE_URL | 已提取到变量 SHARE_URL |

> 示例是**字段说明用**的合成数据，未在真实站点验证；`selector`、`value` 均为示意。

## 10. 示例：一份下载次序表

```json
{
  "schema_version": 2,
  "sequence_id": "seq_5a8c1f70d2_download_v2",
  "service_id": "srv_9d3b1c07a4e2",
  "site_url": "https://www.example-share.com",
  "domain": "example-share.com",
  "seq_type": "download",
  "version": 2,
  "source": "rule",
  "status": "generated",
  "variables": ["SHARE_URL", "DOWNLOAD_DIR", "DOWNLOADED_FILE", "ORIGINAL_SHA256"],
  "created_at": "2026-11-29T22:41:00",
  "verified_at": "",
  "last_passed_at": "",
  "note": "示例数据，用于说明字段；未在真实站点验证",
  "steps": [
    {
      "step": 1,
      "action": "navigate",
      "control_name": "分享页",
      "selector": "",
      "selector_kind": "css",
      "frame": "",
      "value": "<SHARE_URL>",
      "params": {},
      "expected": {"type": "element_visible", "target": "button#download", "value": "", "timeout_ms": 15000, "optional": false},
      "timeout_ms": 15000,
      "note": "从上传得到的分享落地页进入，而不是首页快照"
    },
    {
      "step": 2,
      "action": "download",
      "control_name": "下载",
      "selector": "button#download",
      "selector_kind": "css",
      "frame": "",
      "value": "",
      "params": {"save_to": "DOWNLOAD_DIR"},
      "expected": {"type": "download_started", "target": "", "value": "", "timeout_ms": 60000, "optional": false},
      "timeout_ms": 60000,
      "note": "下载事件监听必须在点击前注册；文件落到本次运行的独立目录"
    },
    {
      "step": 3,
      "action": "verify",
      "control_name": "落盘文件",
      "selector": "",
      "selector_kind": "css",
      "frame": "",
      "value": "",
      "params": {},
      "expected": {"type": "file_exists", "target": "", "value": "<DOWNLOADED_FILE>", "timeout_ms": 15000, "optional": false},
      "timeout_ms": 15000,
      "note": "确认文件确实落盘，而不是只拿到一个 HTML 页面"
    },
    {
      "step": 4,
      "action": "verify",
      "control_name": "文件哈希",
      "selector": "",
      "selector_kind": "css",
      "frame": "",
      "value": "",
      "params": {},
      "expected": {"type": "hash_matches", "target": "", "value": "<ORIGINAL_SHA256>", "timeout_ms": 5000, "optional": false},
      "timeout_ms": 5000,
      "note": "字节数与 SHA-256 一致才算下载成功"
    }
  ]
}
```

---

## 11. 常见操作（Step3+ 直接调用）

```python
from training.config import set_output_dir
from training import store

set_output_dir("training/output")          # 切换数据库所在目录（可选）
store.init_db()                            # 建库/迁移，可重复执行

service_id = store.upsert_service(service_dict)      # service_dict 来自 training.loader
saved = store.save_sequence(service_id, seq)         # 版本化写入，返回 SaveResult
seq = store.current_sequence(service_id, "upload")   # 取当前版本
store.mark_sequence_verified(seq.sequence_id, run_id)  # 仅哈希通过后调用
store.mark_sequence_stale(seq.sequence_id, "定位失败于第 3 步")

run_id = store.create_run(service_id, mode="upload", seq_type="upload",
                          sequence_id=seq.sequence_id, sequence_version=seq.version)
art_id = store.save_artifact(run_id, service_id, filename="t.txt", size_bytes=12,
                             sha256_original="…", share_url="…", file_url="…")
store.record_download(art_id, "…/t.txt", "…")
store.finish_run(run_id, "succeeded")

store.export_sequences("training/output/exports")    # 从库重导出，需重新规划时不用它
```

命令行等价：`python -m training.train --mode export --export-dir <目录>`。

---

## 12. 定位器与会话错误（Step3 产出）

`browser.py` 的 `ControlInfo` 是规划模块的输入，也是执行器解析定位器的依据。

| 字段 | 含义 |
| --- | --- |
| `selector` | 在该控件**所属 frame 内**唯一的 CSS 选择器；开放 shadow root 内为 `host >> inner` 链 |
| `selector_kind` | 目前恒为 `css` |
| `frame` | iframe 链路（`#up-frame`、`#a >> #b`），空串 = 主文档 |
| `unique` / `match_count` | 生成时回查的命中结果；`unique=False` 的控件不允许直接作为动作目标 |
| `visible` / `disabled` / `checked` / `value` | 观察时的控件状态 |
| `label` / `aria_label` | 可访问名称线索，规划时可用来判断控件语义 |

规则：

1. 选择器**不跨快照复用**。执行每一步前都要在当前页面重新解析（`session.act` 内部就是这么做的），
   页面跳转或 SPA 重渲染后旧选择器会失效，必须重新 `observe()`。
2. 命中多个 → `AmbiguousLocatorError`（`LOCATOR_AMBIGUOUS`），禁止默认取第一个；
   命中 0 个 → `LocatorNotFoundError`（`LOCATOR_NOT_FOUND`）。
3. `frame` 失效 → `LOCATOR_NOT_FOUND`，提示重新观察，不做模糊匹配。

会话层错误码（写入 `runs.error_code` 时可直接用）：

| 错误码 | 含义 |
| --- | --- |
| `LOCATOR_NOT_FOUND` | 选择器在当前页面找不到元素 / frame 不存在 / 控件类型不符 |
| `LOCATOR_AMBIGUOUS` | 选择器命中多个元素 |
| `TIMEOUT` | 条件等待超时、下载事件未出现 |
| `NETWORK_ERROR` | 导航失败或网络层错误 |
| `NO_PROGRESS` | 连续多步无页面变化，已中止 |
| `UNSUPPORTED_SCENARIO` | 不支持的场景，`reason` 形如 `CLOSED_SHADOW_ROOT_POSSIBLE`、`CONDITION_NOT_BROWSER_LEVEL:hash_matches` |

`session.wait_for` 支持的条件类型见 `README.md` §5；`link_found / file_exists / hash_matches`
不属于浏览器层，执行器要自己判定（会话层会抛 `UNSUPPORTED_SCENARIO`，不会静默通过）。

---

## 13. 规划产出（Step4）

`analyzer.plan_upload()` / `plan_download()` 返回 `PlanOutcome`，其中 `seq` 是可直接入库的
`OperationSequence`，其余字段说明「为什么有/没有计划」。

| 字段 | 含义 |
| --- | --- |
| `seq` | 通过 `validate_plan` 的次序表；`None` 表示没有可用计划 |
| `source` | `rule` / `llm` / `rule_fallback`（模型失败后由规则产出） |
| `skip_reason` | 无计划时的原因，见下表 |
| `llm_error` | 模型调用失败或未通过校验的原因 |
| `rule_error` | 规则计划未通过校验的原因 |
| `navigation` | 规划期间做过的站内跳转（`from` / `to` / `via`） |
| `candidates` | 参与规划的候选控件数 |
| `language` / `language_evidence` | 页面语言判断与依据 |

注意：入库的 `sequences.source` 只取 `rule` / `llm` / `manual` / `legacy_migration`。
模型失败降级时 `seq.source="rule"`，失败原因写在 `seq.note`（"LLM 未采用: ..."）与
调用方的 `outcome.llm_error` 里，**不要把 `rule_fallback` 写进数据库**。

`skip_reason` 取值：

| 值 | 含义 |
| --- | --- |
| `NO_UPLOAD_ENTRY` | 首页与（一次）内页都没有可用的文件输入框 |
| `DOWNLOAD_NEEDS_SHARE_PAGE` | 首页规划阶段没有分享链接，不生成下载计划（Step6 用分享页重规划） |
| `NO_DOWNLOAD_ENTRY` | 分享页没有真实下载入口 |
| `RULE_PLAN_INVALID` | 规则计划未通过校验，详情见 `rule_error` |

**计划上限**（`PlanPolicy`）：最多 12 步、10 个可执行动作、单步超时 ≤60s、累计 ≤240s，
喂给模型的候选最多 40 个（文件框必留）。

**语言字段的含义**：`services.language` 与 `language_evidence` 来自页面观察，
`services.search_keyword` 是采集清单里的搜索词；两者来源不同，统计时不要合并。
语言未知时保留空串/`unknown`，不按域名后缀猜测。

**校验边界**：`validate_plan` 只做结构校验（动作、候选、参数、条件、规模、代码片段、
上传/下载必备动作），不判断站点是否真的能上传下载；真实能力由 Step5/Step6 的执行与哈希决定。

---

### 13.1 统一规划器（T05 / F11）

`analyzer.Planner` 是 `plan` / `execute` / `full` / `download` / 重训共用的规划入口，
把「模型调用（含预算）→ 结构校验 → 规则降级」收在一处；回放不经过它。

```python
from training.analyzer import Planner

planner = Planner.from_config(plan_rounds=2)   # 无 LLM_API_KEY 时 llm_call=None，只用规则
outcome = planner.plan_upload(site_url=..., domain=..., snapshot=..., session=...)
outcome = planner.plan_download(site_url=..., domain=..., snapshot=..., share_url=...)
```

| 规则 | 说明 |
| --- | --- |
| 有限轮 | `plan_rounds` 1–3；第一轮不合法时把失败原因作为 `last_failure` 再问一次 |
| 预算 | 每次调用先 `budget.acquire_or_raise()`；超限立即停止重试并降级到规则 |
| 校验 | 模型输出必须通过 `validate_plan`（动作白名单、候选定位器、参数、条件、规模）；非法响应不执行 |
| 降级 | `outcome.source=rule_fallback`，`llm_error` 记录每轮原因；入库的 `sequences.source` 仍写 `rule` |
| 模型关闭 | `Planner.from_config()` 返回的 `llm_call` 为 `None`，来源为 `rule`，调用数为 0 |
| 回放 | `replay_upload/replay_download` 只执行已验证次序表，不构造 `Planner`，永远不调用模型 |

`train_upload` / `train_download` 的 `planner` 参数：`None` 表示按配置构建（有 key 才用模型），
显式传 `Planner.rules_only()` 可强制规则。两个函数都会把本次规划摘要写入结果的
`planning` 段：

```json
{"source": "llm", "model_enabled": true, "llm_rounds": 1,
 "llm_error": "", "rule_error": "", "llm_calls": 1, "budget_rejected": 0,
 "candidates": 12}
```

`--plan` 传入的外部上传计划会先在 `_load_plan_file` 里过 `seq.problems()` 与 SHA 版本校验，
`--mode full` 也接受该计划；下载阶段仍从真实分享页重新规划。

## 14. 执行器与上传训练（Step5）

```python
from training.executor import execute_sequence, train_upload

# 通用执行器：按次序表执行，返回每步结果
result = execute_sequence(seq, variables, session, entry_url=..., test_file=tf,
                          evidence_dir=..., run_id=..., link_timeout_ms=30000)

# 上传训练：规划（或给定 seq）→ 执行 → 提取链接 → 新上下文复核 → 写库
summary = train_upload(service, test_file="", manager=manager, store=store,
                       sequence=None, planner=Planner.from_config(), run_dir=...,
                       output_dir=..., link_timeout_ms=30000)
```

`ExecutionResult` 字段：`ok` / `status`（`completed` / `failed`）/ `error_code` / `error` /
`steps`（每步 `step, action, control_name, selector, frame, value_template, value_resolved,
expected_type, expected_ok, ok, elapsed_ms, error_code, error`）/ `variables` / `elapsed_ms`。

**执行规则**

1. 执行前：渲染变量（缺变量 → `MISSING_VARIABLE`）、检查 URL 协议、文件存在、
   选择器命中数量。命中多个 → `LOCATOR_AMBIGUOUS`，**不默认取第一个**；
   命中 0 个只记预检提示，交给动作自身等待（元素可能稍后渲染）。
2. 执行后：有 `expected` 就必须校验；`optional=True` 的失败只记录不中断。
   文件类条件（`file_exists` / `hash_matches`）由执行器算，页面类条件交给 `session.wait_for`。
3. 任何一步失败立即停止，`ok=False`，后续步骤不执行。**动作返回成功不等于步骤成功**。
4. 支持 `upload` 与 `download` 两种次序表；`download` 动作按 `selector` 点击或用变量里的
   文件 URL 直接 GET，落盘后写 `<DOWNLOADED_FILE>`（Step6 见 §15）。
5. `hash_matches` **只**校验 `DOWNLOADED_FILE`。没有下载落盘文件时直接报错，不会退回拿
   `<TEST_FILE>` 和 `<ORIGINAL_SHA256>` 自比（那样没下载也会通过）。
6. 规划阶段产出的上传次序表在识别不到链接框时也会补 `extract_link(SHARE_URL)`，
   所以导出的表自带「上传 + 取链接」，通用执行器执行后 `variables["SHARE_URL"]` 有值。

**测试文件**

- 缺省由 `make_test_file()` 生成：文件名 `trainprobe-<时间戳>-<8位标识>.txt`，
  内容是可读说明 + 确定性填充，**不含任何真实数据**；记录 `path / filename / size_bytes / sha256 / token`。
- 显式 `--test-file` 时只接受现存、非空、≤256KB 的文件，并现算 SHA-256。
- 不存在的文件直接报错，不会偷偷换成新生成的文件。

**分享链接提取**

- 来源：当前页面地址（上传后直接跳转）、`<a href>`、只读输入框/文本框的值、
  `data-url`/`data-link`/`data-share-url`、剪贴板属性、正文里的 HTTP(S) 文本。
- 解析：相对路径、协议相对 `//host/p`、无协议 `host/p`（沿用当前页协议）、绝对 URL。
- 排除：入口页本身、首页、广告/统计域名、帮助/条款/账号/定价类路径、跟踪参数、
  `javascript:` / `blob:` / `data:` / `mailto:` 等非 HTTP 地址。
- **可信门槛**：分数 ≥ 6 且至少一条强证据（含测试标识/文件名、来自只读框或当前页地址、
  路径是 `/s/ /d/ /share/ /download/` 形态、末段是 ≥6 位标识）。不达标的导航链接
  （`/partners`、`/features`）一律进「排除清单」，不会当成分享链接。
- 页面异步生成链接时轮询到超时；超时仍无合格候选 → `LINK_NOT_FOUND`，**不编造 URL**。

**分享链接复核（新上下文，无 Cookie）**

`verify_share_link()` 会新开一个隔离上下文打开链接，记录：
HTTP 状态、最终 URL、标题、是否含测试文件名/标识、真实下载入口
（`<a download>` 或带文件扩展名/下载文案的链接）、是否有密码框、页面阻断信号、截图。

- 可达 ≠ 可用：必须同时满足「HTTP < 400 + 无密码墙 + 能看到文件名/标识或下载入口」
  才记为 `share_verified`。
- `share_verified` 仍只是**中间结果**，最终可用性由 Step6 下载并做哈希校验确认。
- 页面上是 `<button>下载</button>`（没有直接 URL）时，`file_url` 留空，
  在 `download_control` 里记下按钮的 selector/frame，供 Step6 使用。

**存储形态分类**（`artifacts.storage_policy`）

顺序：`p2p_sender_online` > 页面确实给出文件（`anonymous_hosted`）> `requires_auth` >
`captcha_required` > `payment_required` > `unknown`。

- 已经看到文件名/下载入口时，导航里的 “Pricing / Upgrade” 只是营销文案，不算阻断。
- 账号：密码框且有登录文案，或「sign in to upload/download」类文案。
- 验证码：recaptcha / hcaptcha / turnstile / `[class*=captcha]` 或明确文案。
- 付费：付费词必须和 upload/download/required 出现在同一句里。
- P2P：「sender must stay online / keep this tab open / peer-to-peer / 发送方在线」等。
  P2P 计入 `p2p_sender_online`，**不计入** `anonymous_hosted`。

**证据与落库**

- 每次上传写一条 `runs`（`mode=upload`）：`succeeded` / `failed` / `blocked`，`phase` 记录到
  `execute` / `extract_link` / `verify`，失败原因写 `error_code`。
- 执行完成（哪怕没拿到链接）就写一条 `artifacts`：文件名、字节数、原始 SHA-256、`uploaded_at`、
  `share_url`（拿不到则空）、`file_url`（仅当分享页有真实文件 URL）、`storage_policy`。
- `observations(kind=upload_evidence)` 记录分享页复核结果与链接候选理由。
- 证据目录 `runs/<id>/evidence/<domain>/`：`01-upload-page.png`、`02-after-upload.png`、
  `03-share-page.png`、`execution.json`、`execution.md`、`link-candidates.json`、
  `share-verification.json`、`upload-result.json`。
- 次序表照常入库为 `generated`；**上传成功也不调用 `mark_sequence_verified`**。

**边界与安全**

- `--mode execute` 必须用 `--url` 或 `--limit` 限定范围，避免无意中向整张清单提交文件。
- 账号/验证码/付费/P2P 只分类记录，不让单站失败中断整批。

---

## 15. 下载训练与文件校验（Step6）

```python
from training.executor import train_download, verify_file, FileExpectation

summary = train_download(service, artifact, manager=manager, store=store,
                         planner=Planner.from_config(), run_dir=..., timeout_ms=60000)

check = verify_file(FileExpectation(sha256="…", size_bytes=2048), downloaded_path)
```

`train_download` 的输入是 Step5 写回的 `artifacts` 记录（至少含 `share_url`、
`sha256_original`、`size_bytes`）；没有分享链接或没有原始哈希时直接 `MISSING_ARTIFACT`，
不发起「无法判定对错」的下载。

**流程**

1. **新上下文**打开 `share_url`（上传方页面已关闭，不复用上传 Cookie）；
   HTTP 404/410 → `LINK_CONSUMED`，其它 4xx/5xx → `SHARE_LINK_UNREACHABLE`。
2. 观察分享页 → 统一规划器 `plan_download(share_url=...)` 重新规划（预算/校验/降级同 §13.1），
   **不使用上传首页快照**。
   没有真实下载入口 → `NO_DOWNLOAD_ENTRY`；密码框 → `blocked / AUTH_REQUIRED`。
3. 保存下载次序表（`generated`），导出 `runs/<id>/plans/<domain>_download_v<N>.json/.md`。
4. 执行：`download` 动作支持两种形态——
   - 有 `selector`：点击控件并在**点击前**已注册的下载监听上等 `download` 事件，
     文件落到 `<DOWNLOAD_DIR>`（同名自动加序号，不覆盖）；
   - 只有 `value`（文件 URL）：带会话 Cookie 的分块流式 GET（F13）。读取前按
     `Content-Length` 校验 `MAX_DIRECT_DOWNLOAD_BYTES`（默认 64MB，可用
     `TRAIN_MAX_DOWNLOAD_BYTES` 覆盖；未设置、空串、非整数或负数一律回落到默认
     64MB 并在 stderr 告警，只有显式 `"0"` 表示不限，正整数按原值）与磁盘剩余空间（文件大小 + 16MB 预留），
     写入时再按实际字节复检；落盘使用 `.part` 临时文件 + 分块写 + 原子改名，
     拒绝时删除临时文件，不留半截文件。`text/html` 默认拒绝；
     仅当下载内容的 SHA-256 与受信原文件（`<ORIGINAL_SHA256>`）精确匹配时允许落盘
     （原文件本身就是 HTML）。
5. 校验：`verify_file(expectation, downloaded_path)` **先算哈希**，再谈内容类型：
   存在、非空、字节数与 SHA-256 一致即通过，任意格式（含 HTML）都按同一标准判定。
   HTML 仅作诊断标记；哈希不符的 HTML 错误页仍失败，原因里会注明是 HTML。
   任何一项不符都判失败，**HTTP 200 / 按钮点击成功 / 文件名相同不算**。
   `FileExpectation` 必须带 `sha256`：只给 `size_bytes` 会直接判失败（同尺寸的错文件也会过）。
6. 通过后才 `record_download()`，并把下载次序表与对应的上传次序表都标 `verified`。

**链接条件识别**（写入 `observations(kind=download_policy)`）

| 字段 | 含义 |
| --- | --- |
| `one_time` | 页面写明一次性/下载后删除，或下载后再次打开返回 404/410 |
| `expiring` | 页面出现有效期/倒计时文案（如 `link expires in`） |
| `password_required` | 分享页需要密码 |
| `session_bound` | 页面要求原浏览器会话 |
| `after_recheck_status` | 下载后再次打开分享页的 HTTP 状态 |

一次性链接下载后即失效：回放与保存时间测试必须**重新上传**生成新的文件与链接，
不能拿已消耗的链接重试。

**失败判定**：`HASH_MISMATCH` / `SIZE_MISMATCH` / `INVALID_FILE` / `TIMEOUT` /
`LINK_CONSUMED` 都只写失败运行记录，**不改** `sequences.status`，也不写 `download_path`。

**证据**：`runs/<id>/evidence/<domain>/download/` 下有 `01-share-page.png`、
`02-after-download.png`、`03-recheck.png`、`execution.json/md`、`file-verification.json`、
`download-policy.json`、`download-result.json`；下载文件在 `runs/<id>/downloads/<domain>/`。

**边界**：本站不做断点续传；只校验本次落盘文件的字节与哈希。
直链下载已改为分块落盘与大小/空间上限（F13），但**默认上限 64MB、只按小探针实测**，
不要把它当大文件传输工具；`PageSnapshot`/`_looks_like_html` 只读前 512 字节。
P2P 链接在发送方离线后是否可下载，仍不在 Step6 的自动断言范围内。

---

## 16. 回放与统一实际传输（Step7）

```python
from training.replay import (
    replay_upload, replay_download, run_transfer,
    select_transfer_service, retrain_service, load_sequence_for_replay,
)

up = replay_upload(service_id, file_path="", store=store, manager=manager, run_dir=run_dir)
down = replay_download(service_id, up["share_url"], output_dir, store=store,
                       manager=manager, run_dir=run_dir,
                       artifact_id=up["artifact_id"],
                       expected_sha256=up["test_file"]["sha256"],
                       expected_size=up["test_file"]["size_bytes"])

result = run_transfer(store=store, manager=manager, run_dir=run_dir,
                      service_id="srv_...",       # 或 random_mode=True
                      since_days=7, min_size=1, storage_policy="anonymous_hosted")
```

**次序表加载**（`load_sequence_for_replay`）

| 来源 | 规则 |
| --- | --- |
| 默认 | `current_sequence(service_id, seq_type)`，必须 `status=verified` |
| 版本号 | `get_sequence_by_version()`，同样必须 `verified` |
| JSON | `OperationSequence.from_json()`，通过 `problems()` 校验；类型必须匹配；**JSON 内声明的 `status` 也必须是 `verified`** |

`generated` / `stale` 版本一律 `SEQUENCE_NOT_VERIFIED`，回放不做「试一下看能不能跑」。

**结果字段**（`replay_upload` / `replay_download` 共同部分）

| 字段 | 含义 |
| --- | --- |
| `status` | `succeeded` / `failed` / `stale` / `link_consumed` / `page_error` |
| `sequence` | `sequence_id` / `version` / `origin`(database/json) / `status_before` / `status_after` |
| `test_file` | 本次新文件（`path` / `filename` / `size_bytes` / `sha256` / `token`） |
| `training` | 训练基线（artifact、分享链接、SHA-256、大小、下载哈希），与回放分列 |
| `failed_step` | 失败步骤：`step` / `action` / `selector` / `frame` / `error_code` / `error` |
| `verification` | 下载校验详情（存在、字节数、SHA-256、`is_html` 诊断标记、原因） |

**运行模式**

- `replay_upload` / `replay_download`：只回放，不规划、不调用模型。
- `retrain_upload` / `retrain_download`：显式重训（`--retrain-on-failure` 或
  `retrain_service()`），与回放结果分开统计。

**失效规则**

- 执行失败（定位/动作/提取）或下载校验失败 → 对应版本
  `mark_sequence_stale(sequence_id, "第 N 步(...) 错误")`：`status='stale', is_current=0`；
  旧行、步骤 JSON、`runs` 与证据保留。
- 网络错误、分享页 404/410（`LINK_CONSUMED`）不判定次序表失效，只记失败运行。
- 任何失败都**不会**自动改表或创建新版本；需要新版本必须显式重训。
- 成功回放**只刷新本来就是 `verified` 的版本**（更新 `last_passed_at`）；
  `generated` / `stale` 不会被回放晋级——上传回放没有下载与哈希证据，不能算验证通过。
- 重训时即使生成的步骤与失效版本完全相同，也会**新建版本**（stale 版本保留原样）。

**随机候选池**（`store.replay_candidates()`）

必须同时满足：

1. 当前上传、下载两条次序表都 `status='verified' AND is_current=1`；
2. 该服务**最近一次** `replay_upload` 成功，且完成时间在 `since_days` 天内；
3. 该服务**最近一次** `replay_download` 成功，且完成时间在 `since_days` 天内；
4. artifact 的 `size_bytes` 落在 `[min_size, max_size]`（0 表示不限）；
5. `storage_policy` 匹配（空串表示不限，默认 `anonymous_hosted`）。

条件 2、3 看的是「最近一次」，不是「存在过成功记录」：一次失败回放会把服务移出候选池。

候选池按最近回放时间倒序，`select_transfer_service()` 用 `seed` 控制随机；
返回 `mode` / `filters` / `candidate_pool` / `skipped` / `service_id`。
`run_transfer()` 在**上传之前**加载两张表，缺一张就直接报错，不会先传文件再发现下载表不可用。

**边界**：回放不做自动修复；随机池需要历史回放记录（冷启动为空）；
回放下载不做一次性链接的二次访问探测（以训练阶段记录为准）。

---

## 17. 批量训练与检查点（Step8 第一阶段）

```python
from training.batch import (
    select_for_batch, execute_batch, checkpoint_payload, write_checkpoint,
)
from training import store

batch_id = store.create_batch("full", options={"limit": 5}, run_dir=str(run_dir))
store.add_batch_items(batch_id, [{"url": "...", "domain": "...", "source_row": 2}])
execute_batch(store=store, batch_id=batch_id, items=store.batch_items(batch_id),
              worker=worker, checkpoint_path=run_dir / "batch_checkpoint.json",
              max_attempts=2, retry_delay=3, interval=1)
```

**选择条件**（`select_for_batch`）

| 参数 | 含义 |
| --- | --- |
| `resume_batch_id` | 恢复批次：默认排除已完成项；`force=True` 才重跑 |
| `targets` | 指定列表（URL/域名），逗号分隔或文件 |
| `only_failed` | 只取上一批次 `failed` / `blocked` |
| `skip_recent_days` | 跳过 N 天内 `services.last_verified_at` 的服务 |
| `limit` | 过滤之后截取；未给时 CLI 对新批次默认 5 |

**执行与检查点**

- 串行执行；单站异常被捕获为 `UNEXPECTED_ERROR`，继续下一站。
- 只有 `NETWORK_ERROR` / `TIMEOUT` / `EXECUTION_ERROR` / `UNEXPECTED_ERROR` 做有限重试；
  账号、验证码、付费、无入口、定位失败、哈希不符不重试。
- `full` 在上传成功后**立即**把 `status=uploaded`、`artifact_id`、`share_url` 写入检查点，
  再执行下载；这样「上传完成、下载前中断」也能被恢复识别。
- 每项更新后同步写 `batch_checkpoint.json`；结束写 `batch_summary.json`。
- 批次目录由 `batches.run_dir` 固定，恢复不会把摘要拆到新目录。
- 摘要/检查点的每个 `items[]` 都带 `upload_run_id` 与 `download_run_id`（与 DB 的
  `batch_items` 同名字段）；追溯证据不必再经 `artifact_id → artifacts.run_id` 多跳。

**恢复判定**

1. 已完成项（`planned` / `downloaded`）默认跳过；`--force` 才重跑。
2. 有 `artifact_id` 且 `share_url`：新上下文核验（HTTP 可达、无密码、能看到文件名或下载入口），
   可复用则直接下载，不新建 artifact。
3. 链接不可用（404/410/无文件线索）：重新上传，新 artifact 的 `note` 追加
   `批次恢复重新上传：<原因>`，`batch_items.detail_json` 记录
   `previous_artifact_id` 与 `reupload_reason`；旧 artifact 不删除。
4. 没有 artifact 记录：按新上传处理；上传成功后同样先写 `uploaded` 检查点。

**边界**：第一阶段固定串行、没有统计报表；这些已在 §18 补齐。

---

## 18. 日志、统计、预算与并发（Step8 第二阶段）

### 18.1 结构化日志（`training/runlog.py`）

行格式（全角冒号，固定 7 段，便于 grep）：

```text
时间：模块：run_id：service_id：阶段：状态：关键信息
2026-12-04 18:31:50：batch：batch_20261204-183119_52f5：srv_eb70f7cd5048：download：downloaded：阶段=download
```

```python
from training import runlog

runlog.configure(run_dir / "batch.log", echo=True, jsonl=True, module_default="batch")
runlog.emit("batch", "succeeded", "上传完成", run_id=batch_id,
            service_id=service_id, stage="upload")
runlog.close()
```

脱敏规则（写盘前统一执行）：

| 形态 | 处理 |
| --- | --- |
| `sk-...` | `sk-***` |
| `Bearer xxx` / `Basic xxx`（单独出现） | `Bearer ***` / `Basic ***` |
| `Authorization:` / `Proxy-Authorization:` | **整段**（含 Basic/Digest/NTLM 后的凭据）替换为 `***` |
| `api_key/token/cookie/password/secret` + `=`/`:`/`：` | 值替换为 `***`；支持 JSON 引号值（`"api_key": "..."`）与全角冒号（`token：...`） |
| URL 里的 `user:pass@host` | 用 hostname + port 重建主机，凭据不落盘；无协议头的 `user:pass@ip` 抹成 `user:***@ip` |
| 自由文本里的 `http(s)://...`（scheme 大小写均可） | 只保留 `scheme://host[:port]…（路径/参数已脱敏）` |
| 无协议头链接（`www.hostize.com/s/token`） | 有路径/查询串时保留主机，其余抹掉；裸域名与文件名（`run.txt`）不动 |

`.jsonl` 与文本行同源，字段为 `ts/module/run_id/service_id/stage/status/message`；
完整分享链接只保存在 `runs` / `artifacts` / 证据目录，不写日志。

### 18.2 模型预算（`training/budget.py`）

```python
from training.budget import configure, get_budget

configure(200)                 # 0 = 不限；线程安全
if not get_budget().try_acquire():
    ...                        # 由 analyzer 抛 ModelBudgetExceeded 后降级到规则
```

`ModelBudget.snapshot()` → `{max_calls, used, rejected, remaining, unlimited}`，
批次结束时写入 `batches.options.llm_budget`。超限不计为失败，计划来源变为 rule，
`llm_error` 记录 `ModelBudgetExceeded`。

### 18.3 并发执行（`training/batch.py`）

```python
def worker_factory():
    manager = SessionManager()
    def worker(item, attempt): ...
    return worker, manager.close

execute_batch(store=store, batch_id=batch_id, items=items,
              worker_factory=worker_factory,      # 每个任务独立会话
              checkpoint_path=run_dir / "batch_checkpoint.json",
              concurrency=2,                      # 1-8，默认 1
              logger=runlog.active())
```

- `concurrency > 1` 必须给 `worker_factory`，否则 `ValueError`（浏览器会话不能跨线程共享）；
- 检查点写入用进程内锁串行化；`store.connect()` 的 SQLite 超时为 15s；
- 单站异常仍被隔离为 `UNEXPECTED_ERROR`，不影响其它任务；
- 返回 `{batch_id, executed, concurrency, status, counts}`。

### 18.4 统计（`training/stats.py`）

```python
from training.stats import summarize_batch, render_markdown

stats = summarize_batch(store, batch_id)
```

每个指标结构固定：

```json
{
  "value": 1, "unit": "站点（批次项）",
  "numerator": 1, "denominator": 1, "ratio": 1.0,
  "note": "下载落盘且 SHA-256 与原文件一致；不看按钮点击成功"
}
```

指标键：`valid_input / in_scope / attempted / planned / upload_completed /
download_hash_passed / replay_passed / failed / blocked / skipped / unprocessed`。
另有 `rates`（plan_rate/upload_rate/download_rate/end_to_end_rate/replay_rate/failure_rate）、
`by_language`、`by_generation_source`、`by_error_code`、`by_domain`、
`timing`（wall/item 合计与均值）、`model`（calls/budget/cost=unknown）、`trace`（可重算命令）。

`by_language` / `by_generation_source` 的取值来自批次项 `detail`：
`detail.observation.language`（或 `detail.language`）与 `detail.upload.source`。
**full 批次与 plan 批次写同一组字段**：上传成功后 `train_upload` 回填
`observation.detected_language` 与 `sequence.source`，复用旧 artifact 时回落到
`services.language` 与旧上传 run 的序列来源。两者都取不到才记为 `unknown`。

判定规则：

- `upload_completed`：有 `share_url` 且 `artifact_id` 非空，或状态 `uploaded/downloaded`；
- `download_hash_passed`：artifact 的 `download_sha256 == sha256_original` 且 `downloaded_at` 非空；
- `replay_passed`：批次开始后该服务 `replay_upload` 与 `replay_download` 两个 run 都 `succeeded`；
- `unprocessed`：台账内 `pending/running` + `options.unprocessed_by_limit`（上限未纳入）。

CLI：`python -m training.train --mode stats --resume <batch_id|latest> --output-dir <批次目录>`，
不启动浏览器，结果写 `batch_stats_<时间戳>.json/.md`。

### 18.5 回归测试报告（`training/verify_all.py`）

`schema = "verify_report/1"`：

```json
{
  "schema": "verify_report/1",
  "reproducible": {"command": "...", "seed": 7, "repeat": 1, "file_size": 2048,
                   "ordering": "source_row, url",
                   "input_file": "...xlsx", "input_sha256": "...",
                   "db_path": "...db", "db_sha256": "..."},
  "totals": {
    "counts": {"listed_urls": 156, "cases": 1, "executed": 1, "passed": 1,
               "failed": 0, "skipped": 0, "ready": 0, "blocked": 0},
    "rates": {"overall_success_rate": {"value": 1.0, "numerator": 1, "denominator": 1,
                                       "formula": "通过用例数 ÷ 已执行用例数"},
              "check_pass_rate": {...}, "coverage_rate": {...}, "readiness_rate": {...}},
    "failures_by_reason": {"NO_SERVICE_IN_DB": 155},
    "by_url": [{"url": "...", "status": "passed", "checks_passed": 8,
                "checks_total": 8, "pass_rate": 1.0, "reason": ""}]
  },
  "cases": [{"key": "...", "url": "...", "service_id": "...", "status": "passed",
             "checks": [{"name": "hash_match", "ok": true, "reason": "", "detail": {}}],
             "probe": {"path": "...", "sha256": "...", "size_bytes": 2048},
             "run_ids": {"upload": "run_...", "download": "run_..."}, "elapsed": 27.1}]
}
```

用例状态：`passed / failed / skipped`（live）；`ready / blocked`（`--offline`）。
检查项固定 8 个：`service_in_db`、`sequence_upload_verified`、`sequence_download_verified`、
`replay_upload_succeeded`、`share_link_verified`、`replay_download_succeeded`、
`hash_match`、`db_runs_recorded`。

---

## 19. 给后续 Step 的约束

- **Step3（浏览器，已完成）**：`SessionManager` / `BrowserSession` 提供观察、动作、条件等待与资源回收；
  返回 `ControlInfo`，不自己拼次序表。
- **Step4（规划，已完成）**：产出必须通过 `validate_plan`（比 `validate_sequence` 更严：
  目标必须来自候选、参数类型、规模上限、代码片段、下载必须真实入口）。
  下载计划只能用真实分享页快照生成；`visible=False` 的 file input 仍保留。
- **Step5（上传执行，已完成）**：`execute_sequence` 只按次序表动作并校验 `expected`；
  `train_upload` 负责测试文件、链接提取、新上下文复核、存储形态分类与落库。
  上传成功**不等于** `verified`；`share_verified` 只是「分享页可达且能看到文件线索」。
- **Step6（下载校验，已完成）**：`train_download` 从 `artifacts.share_url` 出发，
  新上下文重新规划下载，落盘到 `<run>/downloads/<domain>/`，字节与 SHA-256 一致后
  才 `record_download` + `mark_sequence_verified`（上传与下载两端都标）。
  一次性链接会被消耗，回放/保存时间测试必须重新上传生成新链接。
- **Step7（回放，已完成）**：`replay.py` 只执行已验证次序表，回放不调用模型；
  每次新文件、新上下文、新链接；失败标 `stale`（`is_current=0`，保留旧行与证据）；
  显式重训生成独立 `retrain_*` 运行与新版本，通过后才晋级。
  `run_transfer()` 是统一实际传输入口，随机模式只从 `replay_candidates()` 里挑。
- **Step8 第一阶段（已完成）**：`batches` / `batch_items` 保存逐站检查点；
  `execute_batch` 串行隔离失败并有限重试；恢复先核验旧 artifact 再决定复用或重传；
  不覆盖历史 artifact/次序表。
- **Step8 第二阶段（已完成）**：日志统一走 `runlog.emit`（先脱敏再落盘）；
  统计统一走 `stats.summarize_batch`（禁止再用单一 `success`）；
  模型调用先扣 `budget`；并发只能通过 `worker_factory` 提供独立会话。
  回归测试 `verify_all.py` 只执行已验证次序表，未验证/缺失一律 `skipped` 并写原因，
  不得为了让报告好看而放宽判定。

# T09 交付记录：规则规划器的选择器质量（F-08-01 / F-08-02）

**日期** 2026-12-07　**基线** HEAD `7c2e4f1`（T08 已提交）　**范围** 只改规则规划路径（selector 生成、提交/入口控件挑选、规划期校验），不动执行器语义、不动站点逻辑、不联网跑公网站点
**证据来源** R2-2（`E:\desk\爬虫\测试准备\r2\R2-2_结果.md`）：5 个 `planned` 站 0 通过，其中 3 站死在选择器、1 站死在标题链接

## 1. 两个缺陷的现场

| 编号 | 站点 | 现象 | 根因 |
| --- | --- | --- | --- |
| F-08-01 | grosfichiers.com | 计划里 `upload_file` 的选择器是 `#html5_1k97ntkksfig3vb1r76rrc1hsl4`；两次 plan 得到 `#html5_1k97ntkks…` 与 `#html5_1k97o75dt…`，执行时必然 `LOCATOR_NOT_FOUND` | `sbPath()` 把 `#id` 当第一候选，未判断 id 是否由框架随机生成 |
| F-08-02 | uploadf.com | 计划首步 `click html > body > div > h1 > a`，点击后页面被带到别处，随后 `#fileInput` 定位失败 | 首页无文件框时 `_pick_entry_link()` 按 DOM 顺序取了第一个同源链接（标题里的 `<a>`） |

## 2. 改动

| 文件 | 改动 |
| --- | --- |
| `training/browser.py`（页面内 JS） | 新增 `sbLooksRandom(id)`：`html5_*`、`:r*`（React useId）、`radix/headlessui/mui/react/ember/gwt/yui/j_id` 前缀、纯哈希、≥6 位连续数字、≥18 位且含字母数字的串 → 判为随机，**不作为 selector 候选**；祖先 id 拼接同样过滤。候选顺序改为 稳定id → data-testid/data-test/data-qa → name → aria-label → type → placeholder → 同父同类 nth-of-type |
| 同上 | 新增 `sbRegion(el)`（header/nav/footer/aside → `chrome`；h1/h2/h3 → `heading`）、`sbNearFile(el)`（同 form 内有 file input，或父/祖父级有）；`sbDescribe` 输出 `region`/`in_form`/`near_file` |
| `training/browser.py`（`_to_control`） | `ControlInfo.extra` 带上 `region`/`in_form`/`near_file` |
| `training/analyzer.py` | `_in_chrome()` + `_pick_submit()`：排除 chrome/heading 区域控件；优先 form 内或邻近文件框；只剩一个候选且无邻近证据时降级接受（很多站把按钮放在 form 外） |
| 同上 | `_pick_entry_link()`：标题/页头/导航链接一律跳过；链接文案必须含 upload/send/share/文件/上传/发送/загруз/partag… 等词，否则不当作入口（宁可 `NO_UPLOAD_ENTRY`，也不乱跳） |
| 同上 | `_rule_upload_steps()`：多文件框时优先选带 `name`/`aria-label` 的那个（选择器跨加载稳定）；没有可靠提交控件时记 `details["submit_missing"]="NO_SUBMIT_CONTROL"`，按「选择即上传」继续，**不点任何链接** |
| 同上 | 新增 `_verify_selector_stability()`：规划完成后记一遍每个 selector 的命中数 → 重新加载同一页面 → 再记一遍；「当前=1 但重载后≠1」记为不稳定，写进 `outcome.details["selector_stability"]` 与 `seq.note`（只记录，不改写计划——随机 id 在生成阶段已被排除） |
| `training/tests/check_t09.py` | 新增 6 项正反例（本地临时 HTTP 服务 + 真实浏览器） |
| `training/workflow.py` | `SUITES` 加 `t09`；`EXPECTED_TOTALS.tests` 160 → **166** |
| `README.md`、`training/README.md`、`training/WORKFLOW.md`、`docs/AGENT_PLAN.md`、`skills/file-share-training/SKILL.md` | 组数与分母同步（15 组 / 166） |
| `docs/issues.json` | 新增 `F15`（F-08-01）、`F16`（F-08-02），`fixed_by: T09` |

## 3. 测试（6/6）

```powershell
python -m training.tests.check_t09          # [结果] 6/6 通过
python -m training.workflow --mode acceptance   # 166/166 + 12/12 + 6/6
```

| 用例 | 断言 | 实测选择器 |
| --- | --- | --- |
| 随机 id 不当 selector | 不含 `html5_`/`radix-`，且改选带 name 的文件框 | `input[name="pick"]` |
| 稳定 name 优先 | selector 含 `name="pick"` | `input[name="pick"]` |
| 两次规划一致 | 同页两次 plan 的 `upload_file` selector 相同 | 两次均 `input[name="pick"]` |
| 语义化 id 仍优先 | `#file-upload` 未被一刀切 | `#file-upload` |
| 标题链接不被当成提交 | 只产生 1 个 click，且不是 h1/header/nav 里的 `<a>` | `button[type="submit"]` |
| 只有标题链接则阻断 | `seq is None`、`skip_reason=NO_UPLOAD_ENTRY`、不点任何链接 | — |

回归：`check_browser` 10/10、`check_planner` 20/20、`check_executor` 21/21（`check_browser` 首轮「新标签页接管」偶发一次，单跑两次均 10/10，已确认与新代码无关）。

## 4. 门禁与分母

| 项 | 值 |
| --- | --- |
| 自测 | **166/166**（15 组，新增 t09 6 项） |
| 独立契约 | 12/12 |
| 工作流自测 | 6/6 |
| 结论 | `status=passed`、`exit 0`、`release=true`、`limitations=[]` |

证据：`E:\desk\爬虫\测试准备\r2\acceptance\<run>\workflow.json`

## 5. 明确的边界与取舍

1. **稳定 id 仍排在第一候选**（而不是 name 优先）。理由：`#file-upload` 这类语义 id 最短也最稳，且既有 4 处断言（`#inner-file`、`#start-upload`、`#file-hidden`）依赖它；随机 id 被 `sbLooksRandom` 挡掉后，才轮到 name/aria/type/placeholder。**如果你要严格按「name 优先于 id」，说一声，改一行即可，但要同步改那 4 处断言。**
2. **没有做「可见文本」选择器**：仓库的 `selector_kind` 只有 `css`，加 `text=` 会牵动执行器语义（本轮明确不改）。文本目前只用于**判断**（入口链接文案、文件选择按钮文案），不用于定位。
3. **本轮没有复跑真实站点**：不联网是硬约束。修复由 6 个本地正反例 + 全套门禁证明；grosfichiers / uploadf 是否真能跑通，要等下一轮真实探索（预期：`input[type="file"]` 或 `input[name=…]` 能命中，但站点是否还有别的阻断未知）。
4. **`_pick_submit` 的「邻近文件框」是降级条件**：只剩一个按钮且既不在 form 内也不挨着文件框时仍会接受，否则会把 `<button>` 放在兄弟节点的站点全部判死。
5. **`NO_SUBMIT_CONTROL` 只做标记、不做阻断**：按需求里"退回选择即上传 **或** 标 blocked"的第一支处理；完全阻断会误杀所有自动上传的站点。

# 模式选择与可复现调用

下面的命令从目标项目根目录运行，`python` 替换为实际已验证解释器。原项目声明的独立解释器是 `<PYTHON_EXECUTABLE>`，路径名与实际版本 3.13.14 不同；另一个已有环境也经过兼容性验证。跨机先安装依赖，不要依赖原机器路径。

```powershell
# 完整验收。默认 13 组自测（154 项）+ 独立契约 12 项 + 工作流自测 6 项；
# 全部通过返回 0，有失败返回 7，未充分测试返回 8。
python -m training.workflow --mode acceptance --db <历史数据库> --output-dir <结果根目录>

# 本地 HTTP 服务：真实收文件、训练、生成双次序表、调用独立回放程序、校验并汇总。
python -m training.workflow --mode local-demo --output-dir <结果根目录>

# 对明确指定的已训练服务做在线回归，源库只读，实际改动发生在新快照。
python -m training.workflow --mode verify --db <历史数据库> --only hostize.com --repeat 1 --output-dir <结果根目录>

# 对明确指定清单入口做新的完整训练；输出数据库在本次结果目录/state。
python -m training.workflow --mode train --input <筛查结果.xlsx> --only <精确URL> --output-dir <结果根目录>

# 多个明确目标，默认串行、每站不额外重试。
python -m training.workflow --mode batch --input <清单.xlsx> --only <URL1>,<URL2> --output-dir <结果根目录>

# 单站已验证次序表回放。多站回归用 verify。
python -m training.workflow --mode replay --db <历史数据库> --only <精确URL> --output-dir <结果根目录>
```

从任意工作目录通过 skill 脚本调用：

```powershell
& <Python绝对路径> <skill目录>/scripts/run_workflow.py --project-root <项目绝对路径> --python <Python绝对路径> --mode acceptance --db <库绝对路径> --output-dir <输出绝对路径>
```

建议工作顺序为 acceptance → 阅读失败及已知限制 → local-demo → 按用户明确范围 verify 或 train/replay → 读取 workflow.json 与细项报告 → 汇总。代码验收失败时仍可单独运行受控本地演示以定位问题，但不能自动晋升发布状态。不要在 workflow 成功前自动推送 GitHub。

每次的 `workflow.json` 记录工具版本、模式、各子命令及退出码、日志、数据库来源/快照和限制，并用 `test_totals` 把实测项数与发布分母（154/12/6）逐项核对；裁剪 `--suites` 或分母不一致时返回 `incomplete`（exit 8）且 `product_release_approved=false`，不会把缺口显示成绿色。verify 另记录选定 URL 数、独立已执行 URL 数，避免把 repeat 次数当作覆盖 URL 数。原 verify 报告仍保留，不修改其历史统计以掩盖已知问题。

隔离结果目录不是数据库自动合并机制。确需让新次序表进入长期库时，先审查本次结果，再由维护者按版本和证据导入；不要复制新库覆盖旧库。

"""训练模块配置：运行参数与环境变量的唯一来源。

约定：
- 所有路径以项目根目录（本文件的上一级）为基准，因此从任意工作目录运行都能
  定位到同一份输入清单、同一份数据库，不依赖当前 shell 的 cwd。
- 默认输入是筛查成果 ``网址筛查_可用清单结果.xlsx``（含 域名/URL/IP/国家）。
  旧的 ``文件共享网址.xlsx`` / ``URL列表`` 不再作为默认输入。
- 模型 key、代理只从环境变量读取；本文件不保存任何真实凭据。

导出目录结构（output_dir 默认 training/output）::

    training/output/
      training.db                 # 历史数据库，默认写入目标
      plans/                      # Step1 之前生成的旧计划，保持原样不再覆盖
      runs/<run_id>/              # 每次运行独立目录
        run_summary.json
        plans/<domain>_<type>.json
"""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent

#: 默认输入：筛查产出的可用清单（不是 483 条早期候选）
DEFAULT_INPUT = PROJECT_DIR / "网址筛查_可用清单结果.xlsx"

CONFIG = {
    # ---- 浏览器 ----
    "browser": "playwright",
    "headless": True,
    "nav_timeout_ms": 12000,
    "page_timeout_ms": 8000,
    "js_wait_ms": 1500,
    # 代理地址形如 http://127.0.0.1:7897；为空表示直连
    "proxy": os.environ.get("TRAIN_PROXY", ""),

    # ---- 模型（OpenAI 兼容接口，可选）----
    # 未设置 LLM_API_KEY 时走规则兜底，不导入 openai 包
    "llm_enabled": bool(os.environ.get("LLM_API_KEY")),
    "llm_api_key": os.environ.get("LLM_API_KEY", ""),
    "llm_base_url": os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1"),
    "llm_model": os.environ.get("LLM_MODEL", "gpt-4o-mini"),
    "llm_timeout": 30,
    # 进程内模型调用上限；0（默认）= 不限。批量跑到一半超限时降级到规则，不中断。
    "llm_max_calls": int(os.environ.get("LLM_MAX_CALLS", "0") or 0),

    # ---- 输入 ----
    "input_xlsx": str(DEFAULT_INPUT),
    # None = 自动选择首张含 URL 列的工作表；也可指定具体表名
    "input_sheet": None,
    "limit": None,

    # ---- 输出 ----
    "output_dir": str(BASE_DIR / "output"),
}

# 由 output_dir 派生的路径，保持旧字段名以兼容已有代码
CONFIG["db_path"] = str(Path(CONFIG["output_dir"]) / "training.db")
CONFIG["plans_dir"] = str(Path(CONFIG["output_dir"]) / "plans")
CONFIG["logs_dir"] = str(Path(CONFIG["output_dir"]) / "logs")


def set_output_dir(path: str | Path) -> None:
    """切换输出目录，同时更新派生的数据库与计划目录。

    只改内存中的配置，不创建目录、不动已有文件；
    目录在真正写库/写文件时由调用方创建。
    """
    out = Path(path).expanduser()
    if not out.is_absolute():
        out = (Path.cwd() / out).resolve()
    CONFIG["output_dir"] = str(out)
    CONFIG["db_path"] = str(out / "training.db")
    CONFIG["plans_dir"] = str(out / "plans")
    CONFIG["logs_dir"] = str(out / "logs")


def ensure_output_dir() -> Path:
    """确保输出目录存在并返回它。仅在真正要写数据时调用。"""
    out = Path(CONFIG["output_dir"])
    out.mkdir(parents=True, exist_ok=True)
    return out

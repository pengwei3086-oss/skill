"""训练流程主入口（Step8：训练、回放、批量、统计）。

九种模式，边界写死在代码里：

- ``--mode list``   仅加载名单。不导入 playwright、不启动浏览器、不写数据库。
- ``--mode plan``   规划模式（默认）：生成上传/下载次序表 → 结构校验 → 入库（新版本）→ 导出 JSON。
                    **不上传文件、不下载、不做哈希校验**，所以状态只能是 ``generated``。
- ``--mode export`` 从数据库重新导出次序表（JSON + 四列表 markdown），不重新规划。
- ``--mode execute`` 真实上传训练：生成测试文件 → 规划/读取次序表 → 执行 → 提取分享链接
                    → 新上下文验证 → 写 runs / artifacts / 证据。**不做下载校验**。
- ``--mode full``   上传 + 关闭上传页面 + 新上下文下载 + 字节/SHA-256 校验。
- ``--mode download`` 按已有 artifact（或链接+哈希）重新下载并校验。
- ``--mode replay`` 回放已验证的上传/下载次序表：新文件、新上下文、新链接、哈希校验；
                    不规划、不调用模型；失败标 stale 并保留旧版本。
- ``--mode transfer`` 统一实际传输：指定服务，或从近期回放通过的候选池随机选。
- ``--mode stats``  从库重算批次统计（单位/分子/分母/拆分），不启动浏览器。

从项目根目录运行::

    python -m training.train --mode list --limit 5
    python -m training.train --mode full --url hostize.com --output-dir training/output/step7_flow
    python -m training.train --mode replay --url hostize.com --output-dir training/output/step7_flow
    python -m training.train --mode transfer --random --since-days 7
    python -m training.train --mode export --export-dir training/output/exports
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

# 支持两种调用方式：python -m training.train（推荐）与 python training/train.py
if __package__ in (None, ""):  # pragma: no cover - 仅直接执行脚本时触发
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from training.config import CONFIG, ensure_output_dir, set_output_dir
from training.errors import (
    DependencyError,
    InputError,
    PlanValidationError,
    TrainingError,
)
from training import runlog
from training.batch import (
    checkpoint_payload,
    execute_batch,
    parse_targets,
    select_for_batch,
    services_from_batch,
    should_skip_item,
    write_checkpoint,
)
from training.loader import LoadResult, load_services
from training.stats import render_markdown, summarize_batch

MODE_LIST = "list"
MODE_PLAN = "plan"
MODE_EXPORT = "export"
MODE_EXECUTE = "execute"
MODE_DOWNLOAD = "download"
MODE_FULL = "full"
MODE_REPLAY = "replay"
MODE_TRANSFER = "transfer"
MODE_STATS = "stats"

#: 运行跑完但结果不是 succeeded（失败/阻塞/跳过）时的退出码。
#: 0 只留给「真的成功了」，否则 shell/批处理会把失败当成功。
EXIT_RUN_FAILED = 7


# --------------------------------------------------------------------------- #
# 前置检查
# --------------------------------------------------------------------------- #
def _check_browser_deps() -> None:
    """规划模式开始前确认 Playwright 与 Chromium 可用，缺什么就直说。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise DependencyError(
            "缺少依赖 playwright，规划模式无法启动浏览器",
            "执行: python -m pip install -r training/requirements.txt",
        ) from exc

    try:
        with sync_playwright() as pw:
            exe = Path(pw.chromium.executable_path)
    except Exception as exc:  # noqa: BLE001 - Playwright 启动异常类型不稳定
        raise DependencyError(
            f"Playwright 初始化失败: {type(exc).__name__}: {exc}",
            "执行: python -m playwright install chromium",
        ) from exc

    if not exe.exists():
        raise DependencyError(
            f"未找到 Chromium 可执行文件: {exe}",
            "执行: python -m playwright install chromium",
        )


def _check_llm_deps() -> None:
    """开了模型但没装 openai 时，明确降级而不是运行中才炸。"""
    if not CONFIG.get("llm_enabled"):
        return
    try:
        import openai  # noqa: F401
    except ImportError:
        CONFIG["llm_enabled"] = False
        print(
            "[警告] 已设置 LLM_API_KEY 但未安装 openai 包，本次回退到规则规划。\n"
            "       安装: python -m pip install \"openai>=1.40,<2\"",
            file=sys.stderr,
        )


# --------------------------------------------------------------------------- #
# 加载
# --------------------------------------------------------------------------- #
def _load(args: argparse.Namespace) -> LoadResult:
    path = args.input_path or CONFIG["input_xlsx"]
    sheet = args.sheet if args.sheet is not None else CONFIG.get("input_sheet")
    limit = args.limit if args.limit is not None else CONFIG.get("limit")
    return load_services(path, sheet=sheet, limit=limit, only_url=args.only_url)


def _print_input_brief(result: LoadResult, show: int = 10) -> None:
    counts = result.counts
    print(f"[输入] 文件: {result.source_file}")
    print(f"[输入] 工作表: {result.sheet}（表头位于第 {result.header_row} 行）")
    print(
        "[输入] 数据行 {total_rows}；有效 {loaded}；跳过 {skipped}；重复 {duplicates}".format(
            **counts
        )
    )
    reasons = result.skipped_by_reason()
    if reasons:
        detail = "，".join(f"{k}={v}" for k, v in sorted(reasons.items()))
        print(f"[输入] 跳过原因: {detail}")
        for item in result.skipped[:3]:
            raw = item.raw[:40] or "(空行)"
            print(f"        行 {item.row}: {item.reason} <- {raw}")
        if len(result.skipped) > 3:
            print(f"        其余 {len(result.skipped) - 3} 条见 run_summary / json 导出")
    if result.duplicates:
        for item in result.duplicates[:3]:
            print(f"[输入] 行 {item.row} 与行 {item.duplicate_of_row} 规范化后重复，已跳过")
    if show and result.services:
        print(f"[输入] 前 {min(show, len(result.services))} 条:")
        for svc in result.services[:show]:
            print(
                f"        行 {svc['source_row']:>4}  {svc['url']:<46} "
                f"域名={svc['domain']:<24} 国家={svc['country'] or '未知'}"
            )


def _write_json(path: Path, payload: object) -> None:
    """先写临时文件再替换，避免中途失败留下半个 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def run_list(args: argparse.Namespace) -> int:
    """仅加载名单：不启动浏览器、不写数据库。"""
    result = _load(args)
    _print_input_brief(result, show=args.show)

    if args.json_out:
        out = Path(args.json_out).expanduser()
        if not out.is_absolute():
            out = (Path.cwd() / out).resolve()
        payload = {
            "source_file": result.source_file,
            "sheet": result.sheet,
            "header_row": result.header_row,
            "counts": result.counts,
            "skipped_by_reason": result.skipped_by_reason(),
            "skipped": [item.__dict__ for item in result.skipped],
            "duplicates": [item.__dict__ for item in result.duplicates],
            "services": result.services,
        }
        _write_json(out, payload)
        print(f"[输出] 名单导出: {out}")

    print("[模式] list：仅加载名单，未启动浏览器、未写数据库")
    return 0


# --------------------------------------------------------------------------- #
# 规划
# --------------------------------------------------------------------------- #
def _safe_name(text: str) -> str:
    return "".join(c if c.isalnum() or c in ".-_" else "_" for c in text)


def _export_plan(seq, plans_dir: Path) -> Path:
    stem = f"{_safe_name(seq.domain)}_{seq.seq_type}_v{seq.version or 0}"
    path = plans_dir / f"{stem}.json"
    if path.exists():
        # 同一 plans 目录里同域不同入口会撞名：不要静默覆盖别人写的计划
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 坏文件不值得中断整批
            existing = {}
        old_service = str(existing.get("service_id") or "")
        if old_service and seq.service_id and old_service != seq.service_id:
            stem = f"{stem}_{str(seq.service_id)[-6:] or 'x'}"
            path = plans_dir / f"{stem}.json"
    _write_json(path, seq.to_dict())
    md_path = plans_dir / f"{stem}.md"
    md_path.write_text(seq.to_markdown(), encoding="utf-8")
    return path


def _persist_outcome(store, service_id: str, outcome, plans_dir: Path) -> dict:
    """把规划结果落库（版本化）并导出；没有计划时只记录原因。"""
    info = {
        "steps": 0,
        "sequence_id": "",
        "version": 0,
        "save_action": "",
        "is_current": False,
        "source": outcome.source,
        "skip_reason": outcome.skip_reason,
        "llm_error": outcome.llm_error,
        "rule_error": outcome.rule_error,
        "navigation": outcome.navigation,
        "error_code": "",
        "error": "",
    }
    seq = outcome.seq
    if seq is None:
        info["save_action"] = "skipped"
        if outcome.skip_reason == "RULE_PLAN_INVALID":
            info["error_code"] = "INVALID_PLAN"
            info["error"] = outcome.rule_error
        elif outcome.skip_reason == "NO_UPLOAD_ENTRY":
            info["error_code"] = "NO_UPLOAD_ENTRY"
        elif outcome.skip_reason == "TOOL_FRAME_ERROR":
            # T14：读不到内嵌 iframe 是工具侧受限，不能记成"站点没有上传入口"
            info["error_code"] = "TOOL_FRAME_ERROR"
            info["error"] = "工具无法读取内嵌 iframe，内部控件未纳入观察"
        elif outcome.skip_reason == "TOOL_DOM_UNREADABLE":
            # T15：closed shadow root / 跨域区域读不到，同样是工具侧受限
            info["error_code"] = "TOOL_DOM_UNREADABLE"
            info["error"] = "工具无法读取页面局部 DOM（closed shadow root / 跨域），内部控件未纳入观察"
        return info

    info["steps"] = len(seq.steps)
    try:
        saved = store.save_sequence(service_id, seq)
    except PlanValidationError as exc:
        info["save_action"] = "invalid"
        info["error_code"] = "INVALID_PLAN"
        info["error"] = exc.message
        return info

    info.update(
        sequence_id=saved.sequence_id,
        version=saved.version,
        save_action=saved.action,
        is_current=saved.is_current,
    )
    _export_plan(seq, plans_dir)
    return info


def _planner() -> dict:
    """延迟导入规划模块：list 模式不碰浏览器，也不碰模型。"""
    from training.analyzer import make_llm_call, plan_download, plan_upload

    return {"plan_upload": plan_upload, "plan_download": plan_download, "llm": make_llm_call()}


def train_one(manager, service: dict, plans_dir: Path, store,
              explore: bool = False, test_file: str = "",
              plan_rounds: int = 1) -> dict:
    """对单个站点跑一次规划：一个站点一个独立 context，观察完即释放。"""
    result = {
        "url": service["url"],
        "domain": service["domain"],
        "source_row": service["source_row"],
        "service_id": "",
        "status": "unknown",
        "error_code": "",
        "error": "",
        "observation": {},
        "upload": {},
        "download": {},
        "elapsed": 0.0,
    }
    started = time.time()

    session = manager.open(service["url"])
    try:
        if session.error:
            result["status"] = "page_error"
            result["error_code"] = "NETWORK_ERROR"
            result["error"] = session.error
            return result

        snapshot = session.observe(settle=True)
        if snapshot.error:
            result["status"] = "page_error"
            result["error_code"] = "NETWORK_ERROR"
            result["error"] = snapshot.error
            return result

        planner = _planner()
        up = planner["plan_upload"](
            site_url=service["url"],
            domain=service["domain"],
            snapshot=snapshot,
            session=session,
            test_file=test_file,
            explore=explore,
            llm_call=planner["llm"],
            rounds=plan_rounds,
        )

        # 语言判断与搜索来源分开存：language 来自页面，search_keyword 来自采集清单
        enriched = dict(service)
        enriched["language"] = up.language
        enriched["language_evidence"] = up.language_evidence
        service_id = store.upsert_service(enriched)
        result["service_id"] = service_id

        result["observation"] = {
            "url": snapshot.url,
            "title": snapshot.title,
            "lang": snapshot.lang,
            "detected_language": up.language,
            "language_evidence": up.language_evidence,
            "search_keyword": service.get("keyword", ""),
            "ready_state": snapshot.ready_state,
            "tab_count": snapshot.tab_count,
            "control_count": len(snapshot.controls),
            "file_inputs": len(snapshot.file_inputs),
            "frames": snapshot.frames,
            "popups": [p.kind for p in snapshot.popups],
            "warnings": snapshot.warnings,
            "unsupported": snapshot.unsupported,
            "candidates": up.candidates,
            "navigation": up.navigation,
        }

        # F-08-04：plan 模式也把规划期判断写进摘要，批量结果可直接读取
        from training.analyzer import planning_evidence

        result["planning"] = planning_evidence(up)
        result["planning"]["nav_retry"] = bool(getattr(session, "nav_retry", False))
        result["planning"]["nav_attempts"] = int(getattr(session, "nav_attempts", 1) or 1)

        result["upload"] = _persist_outcome(store, service_id, up, plans_dir)

        # 下载计划必须基于真实分享页；首页规划阶段明确不生成，避免假计划
        down = planner["plan_download"](
            site_url=service["url"],
            domain=service["domain"],
            snapshot=snapshot,
            share_url="",
            llm_call=None,
        )
        result["download"] = _persist_outcome(store, service_id, down, plans_dir)

        if up.seq is not None:
            result["status"] = "planned"
        elif up.skip_reason == "NO_UPLOAD_ENTRY":
            result["status"] = "no_upload_entry"
            result["error_code"] = "NO_UPLOAD_ENTRY"
            if snapshot.unsupported:
                result["error"] = "未识别到文件上传入口；" + "；".join(snapshot.unsupported[:2])
            else:
                result["error"] = "未识别到文件上传入口（可能非直传服务或页面为动态加载）"
        elif up.skip_reason == "TOOL_FRAME_ERROR":
            # T14：iframe 读不到 → 工具侧失败（TOOL），不是站点没有入口（L0）
            result["status"] = "failed"
            result["error_code"] = "TOOL_FRAME_ERROR"
            frames = (up.details or {}).get("frame_errors") or snapshot.unsupported or []
            result["error"] = "工具无法读取内嵌 iframe，内部控件未纳入观察" + (
                "；" + "；".join(str(item) for item in frames[:2]) if frames else ""
            )
        elif up.skip_reason == "TOOL_DOM_UNREADABLE":
            # T15：closed shadow root / 跨域读不到 → 同样是工具侧失败
            result["status"] = "failed"
            result["error_code"] = "TOOL_DOM_UNREADABLE"
            hits = (up.details or {}).get("unreadable") or snapshot.unsupported or []
            result["error"] = "工具无法读取页面局部 DOM（closed shadow root / 跨域），内部控件未纳入观察" + (
                "；" + "；".join(str(item) for item in hits[:2]) if hits else ""
            )
        else:
            result["status"] = "invalid_plan"
            result["error_code"] = "INVALID_PLAN"
            result["error"] = up.rule_error or up.llm_error or up.skip_reason
        return result
    finally:
        # 无论成功、异常还是超时，都释放该站点的页面与上下文
        session.close()
        result["elapsed"] = round(time.time() - started, 2)


# --------------------------------------------------------------------------- #
# 批量训练（Step8 第一阶段）
# --------------------------------------------------------------------------- #
def _resolve_resume(args: argparse.Namespace, store, mode: str) -> str:
    if not args.resume:
        return ""
    if args.resume == "latest":
        batch = store.latest_batch(mode)
        if not batch:
            raise InputError(
                f"没有可恢复的 {mode} 批次",
                "先运行一次 --batch 创建批次",
            )
    else:
        batch = store.get_batch(args.resume)
        if not batch:
            raise InputError(f"批次不存在: {args.resume}", "检查 --resume 的 batch_id")

    if batch["mode"] != mode:
        raise InputError(
            f"批次 {batch['batch_id']} 的模式是 {batch['mode']}，不能用 --mode {mode} 恢复",
            "恢复时保持模式一致",
        )
    # 批次目录里的检查点与证据绑定创建时的 output 目录；换目录恢复会让摘要与数据库分裂
    expected = (batch.get("options") or {}).get("output_dir")
    batch_root = Path(expected).resolve() if expected else Path(batch["run_dir"]).parent.parent.resolve()
    current_root = Path(CONFIG["output_dir"]).resolve()
    if batch_root != current_root:
        raise InputError(
            f"批次属于 {batch_root}，与当前 --output-dir {current_root} 不一致",
            "恢复时使用创建批次时的 --output-dir",
        )
    return batch["batch_id"]


def _load_for_batch(args: argparse.Namespace):
    """批量模式自行应用过滤与上限，所以先加载完整清单。"""
    path = args.input_path or CONFIG["input_xlsx"]
    sheet = args.sheet if args.sheet is not None else CONFIG.get("input_sheet")
    return load_services(path, sheet=sheet, limit=None, only_url=args.only_url)


def _batch_setup(args: argparse.Namespace, mode: str):
    from training import budget, store as store_module

    _check_browser_deps()
    if args.output_dir:
        set_output_dir(args.output_dir)
    output_dir = ensure_output_dir()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    run_dir = output_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    budget.configure(getattr(args, "llm_max_calls", 0) or CONFIG.get("llm_max_calls") or 0)
    log_path = Path(args.log_dir) / f"batch-{run_id}.log" if args.log_dir else run_dir / "batch.log"
    runlog.configure(log_path, echo=True, jsonl=True, module_default="batch")

    db_report = store_module.init_db()
    _print_db_report(db_report)
    print(f"[批次] 运行目录: {run_dir}")
    print(f"[批次] 数据库: {CONFIG['db_path']}")
    print(f"[批次] 日志: {log_path}")
    print(f"[批次] 模型预算: {budget.snapshot()}")
    return store_module, run_dir


def _batch_service_items(store, services: list[dict]) -> list[dict]:
    items = []
    for service in services:
        service_id = service.get("service_id") or store.find_service_id(service["url"]) or ""
        items.append(
            {
                "url": service["url"],
                "domain": service.get("domain") or "",
                "source_row": service.get("source_row") or 0,
                "service_id": service_id,
            }
        )
    return items


def _open_or_resume_batch(
    args: argparse.Namespace,
    store,
    mode: str,
    loaded,
    run_dir: Path,
    targets: list[str],
    limit: int | None,
):
    """创建新批次或读取旧批次，返回（batch_id, 要执行的项, 选择元信息）。"""
    resume_id = _resolve_resume(args, store, mode)
    selected, skipped, meta = select_for_batch(
        loaded,
        store,
        mode=mode,
        resume_batch_id=resume_id,
        targets=targets,
        only_failed=args.only_failed,
        skip_recent_days=args.skip_recent,
        limit=limit,
        force=args.force,
    )
    meta.update(
        {
            "output_dir": str(CONFIG["output_dir"]),
            "input_file": getattr(loaded, "source_file", ""),
            "sheet": getattr(loaded, "sheet", ""),
            "retry": args.retry,
            "retry_delay": args.retry_delay,
            "interval": args.delay,
            "concurrency": getattr(args, "concurrency", 1),
            "llm_max_calls": getattr(args, "llm_max_calls", 0) or CONFIG.get("llm_max_calls") or 0,
            # T22（F-R7-06）：生效超时写进批次 options，报告不必再靠命令行复述
            "effective_nav_ms": CONFIG.get("effective_nav_ms"),
            "effective_page_ms": CONFIG.get("effective_page_ms"),
            "effective_link_ms": CONFIG.get("effective_link_ms"),
            "effective_download_ms": CONFIG.get("effective_download_ms"),
        }
    )

    if resume_id:
        batch_id = resume_id
        selected_urls = {s["url"] for s in selected}
        for item in store.batch_items(batch_id):
            if item["entry_url"] in selected_urls:
                continue
            if item["entry_url"] in {s["url"] for s in skipped}:
                store.update_batch_item(
                    batch_id,
                    item["entry_url"],
                    status="skipped",
                    stage="filter",
                    error_code="RECENTLY_VERIFIED",
                    detail_json=json.dumps({"skip_reason": "RECENTLY_VERIFIED"}, ensure_ascii=False),
                    finished_at=datetime.now().isoformat(timespec="seconds"),
                )
    else:
        batch_id = store.create_batch(
            mode,
            input_file=getattr(loaded, "source_file", ""),
            sheet=getattr(loaded, "sheet", ""),
            options=meta,
            run_dir=str(run_dir),
        )
        store.add_batch_items(batch_id, _batch_service_items(store, selected + skipped))
        for item in skipped:
            store.update_batch_item(
                batch_id,
                item["url"],
                status="skipped",
                stage="filter",
                error_code="RECENTLY_VERIFIED",
                detail_json=json.dumps({"skip_reason": "RECENTLY_VERIFIED"}, ensure_ascii=False),
                finished_at=datetime.now().isoformat(timespec="seconds"),
            )
        print(f"[批次] 新建 {batch_id}；输入有效 {meta['valid_input']}，"
              f"本轮选中 {len(selected)}，跳过近期已验证 {len(skipped)}")

    selected_urls = {s["url"] for s in selected}
    items = [
        item for item in store.batch_items(batch_id)
        if item["entry_url"] in selected_urls and not should_skip_item(item, mode, args.force)
    ]
    return batch_id, items, meta


def _finalize_batch(
    store, batch_id: str, summary_path: Path, selection: dict | None = None
) -> None:
    items = store.batch_items(batch_id)
    bad = [i for i in items if i["status"] in ("failed", "blocked", "pending", "running")]
    store.finish_batch(batch_id, "partial" if bad else "completed")
    payload = checkpoint_payload(store, batch_id)
    if selection:
        payload["selection"] = selection
    _write_json(summary_path, payload)


def _print_batch_line(index: int, total: int, item: dict) -> None:
    print(
        f"[{index:>3}/{total}] {item['status']:<10} {item['domain']:<26} "
        f"stage={item['stage'] or '-':<12} attempts={item['attempts']}  "
        f"{(item['error'] or '')[:46]}"
    )


def _load_keys(services: list[dict]) -> dict[str, dict]:
    return {s["url"]: s for s in services}


def _llm_accounting(store, batch_id: str, before: dict, after: dict) -> dict:
    """全局调用增量与各站点任务局部计数对账（F12）。

    站点级数字来自 ``analyzer.llm_task_counts()``（每站独立 contextvars 计数器，
    重试按站累计）；全局数字是进程计数在批次前后的差。两者应相等，不等就说明
    有调用落在任务边界之外，或计数被并发串账 —— 这种情况在报告里如实标出。
    """
    items = store.batch_items(batch_id)
    task_calls = sum(int((i.get("detail") or {}).get("llm_calls") or 0) for i in items)
    task_errors = sum(int((i.get("detail") or {}).get("llm_errors") or 0) for i in items)
    global_calls = max(0, int(after.get("calls", 0)) - int(before.get("calls", 0)))
    global_failures = max(0, int(after.get("failures", 0)) - int(before.get("failures", 0)))
    global_budget = max(
        0, int(after.get("budget_rejected", 0)) - int(before.get("budget_rejected", 0))
    )
    return {
        "global_calls_delta": global_calls,
        "task_calls_sum": task_calls,
        "calls_match": global_calls == task_calls,
        "global_failures_delta": global_failures,
        "global_budget_rejected_delta": global_budget,
        "task_errors_sum": task_errors,
        "errors_match": global_failures + global_budget == task_errors,
        "note": "站点数字=任务局部计数（contextvars，重试按站累计）；全局=进程前后差",
    }


def _write_stats(store, batch_id: str, run_dir: Path, selection: dict | None = None) -> dict:
    """把统计写进批次目录，并把模型预算用量回填到批次记录。"""
    from training import budget

    stats = summarize_batch(store, batch_id, selection=selection)
    store.update_batch_options(
        batch_id,
        llm_budget=budget.snapshot(),
        concurrency=(selection or {}).get("concurrency"),
    )
    # 回填后再取一次，保证 markdown 里的预算与批次记录一致
    stats = summarize_batch(store, batch_id)
    json_path = run_dir / "batch_stats.json"
    md_path = run_dir / "batch_stats.md"
    _write_json(json_path, stats)
    md_path.write_text(render_markdown(stats), encoding="utf-8")

    m = stats["metrics"]
    print(
        f"[统计] 尝试 {m['attempted']['value']}/{m['in_scope']['value']}；"
        f"计划 {m['planned']['value']}；上传 {m['upload_completed']['value']}；"
        f"哈希通过 {m['download_hash_passed']['value']}；"
        f"失败 {m['failed']['value']}；阻塞 {m['blocked']['value']}；"
        f"跳过 {m['skipped']['value']}；未处理 {m['unprocessed']['value']}"
    )
    print(
        f"[统计] 端到端通过率 {stats['rates']['end_to_end_rate']}；"
        f"模型调用 {stats['model']['calls']} 次；明细: {json_path}"
    )
    return stats


def run_batch_plan(args: argparse.Namespace) -> int:
    """批量规划：逐站生成/更新上传下载次序表，失败隔离并可恢复。"""
    if args.explore and not args.test_file:
        raise InputError(
            "--explore 需要同时给出 --test-file",
            "探索会真的选中文件以触发后续按钮，可能造成站点侧上传",
        )
    loaded = _load_for_batch(args)
    _print_input_brief(loaded, show=0)
    if not loaded.services:
        raise InputError("没有加载到任何有效站点", "检查清单内容或去掉筛选条件")

    store, run_dir = _batch_setup(args, "plan")

    resume_id = _resolve_resume(args, store, "plan")
    limit = args.limit if args.limit is not None else (None if resume_id else 5)
    targets = parse_targets(args.only or "", args.only_file or "")
    batch_id, items, meta = _open_or_resume_batch(
        args, store, "plan", loaded, run_dir, targets, limit
    )
    batch = store.get_batch(batch_id) or {}
    if batch.get("run_dir"):
        run_dir = Path(batch["run_dir"])
    plans_dir = run_dir / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = run_dir / "batch_checkpoint.json"
    summary_path = run_dir / "batch_summary.json"

    if not items:
        print("[批次] 没有需要处理的站点（可能全部已完成或没有失败项）")
        _finalize_batch(store, batch_id, summary_path, meta)
        return 0

    from training.analyzer import llm_stats, llm_task_counts
    from training.browser import SessionManager

    service_map = _load_keys(services_from_batch(store, batch_id) or loaded.services)
    for service in loaded.services:
        service_map.setdefault(service["url"], service)

    def make_worker():
        """每个并发任务独立 SessionManager；结束一定关闭，避免遗留页面。"""
        manager = SessionManager()
        # 同一项可能被重试；累计本项所有尝试的调用数，站点总数才对得上全局。
        totals: dict[str, dict] = {}

        def worker(item: dict, attempt: int) -> dict:
            service = service_map.get(item["entry_url"]) or {
                "url": item["entry_url"], "domain": item["domain"],
                "source_row": item["source_row"] or 0,
            }
            with llm_task_counts() as counts:
                r = train_one(
                    manager, service, plans_dir, store,
                    explore=args.explore, test_file=args.test_file or "",
                    plan_rounds=getattr(args, "plan_rounds", 2),
                )
            bucket = totals.setdefault(
                item["entry_url"], {"llm_calls": 0, "llm_errors": 0}
            )
            bucket["llm_calls"] += counts.calls
            bucket["llm_errors"] += counts.failures + counts.budget_rejected
            if r["status"] == "planned":
                status = "planned"
            elif r["status"] == "no_upload_entry":
                status = "blocked"
            else:
                status = "failed"
            return {
                "status": status,
                "stage": "plan",
                "service_id": r.get("service_id", ""),
                "error_code": r.get("error_code", ""),
                "error": r.get("error", ""),
                "detail": {
                    "result_status": r["status"],
                    "upload": {k: v for k, v in (r.get("upload") or {}).items()
                               if k in ("steps", "version", "save_action", "source",
                                        "skip_reason", "llm_error")},
                    "observation": {
                        "language": (r.get("observation") or {}).get("detected_language", ""),
                        "file_inputs": (r.get("observation") or {}).get("file_inputs", 0),
                        "frames": (r.get("observation") or {}).get("frames", []),
                    },
                    "planning": r.get("planning") or {},
                    "llm_calls": bucket["llm_calls"],
                    "llm_errors": bucket["llm_errors"],
                    "elapsed": r.get("elapsed", 0.0),
                },
            }

        return worker, manager.close

    print(f"[批次] {batch_id}：执行 {len(items)} 项；重试上限 {args.retry} 次；"
          f"并发 {args.concurrency}")
    runlog.emit("batch", "start", f"开始批次 {batch_id}",
                run_id=batch_id, stage="mode=plan")
    llm_before = llm_stats()
    result = execute_batch(
        store=store, batch_id=batch_id, items=items, worker_factory=make_worker,
        checkpoint_path=checkpoint_path,
        max_attempts=max(1, args.retry + 1),
        retry_delay=args.retry_delay, interval=args.delay, force=args.force,
        concurrency=args.concurrency, logger=runlog.active(),
    )
    accounting = _llm_accounting(store, batch_id, llm_before, llm_stats())
    store.update_batch_options(batch_id, llm_accounting=accounting)

    summary = checkpoint_payload(store, batch_id)
    summary["selection"] = meta
    summary["llm_accounting"] = accounting
    summary["summary_path"] = str(summary_path)
    summary["checkpoint_path"] = str(checkpoint_path)
    _write_json(summary_path, summary)

    final_items = store.batch_items(batch_id)
    for index, item in enumerate(final_items, start=1):
        _print_batch_line(index, len(final_items), item)
    print(f"[批次] 状态={result['status']}；计数={result['counts']}")
    print(f"[对账] 全局调用增量={accounting['global_calls_delta']}；"
          f"站点计数之和={accounting['task_calls_sum']}；"
          f"{'一致' if accounting['calls_match'] else '不一致（见 batch_stats）'}")
    print(f"[批次] 检查点: {checkpoint_path}")
    _write_stats(store, batch_id, run_dir, meta)
    runlog.emit("batch", result["status"], f"批次结束，计数={result['counts']}",
                run_id=batch_id, stage="finish")
    if result["status"] in ("partial", "interrupted"):
        print(f"[批次] 恢复: python -m training.train --mode plan --batch --resume {batch_id}")
    return 0


def _artifact_reusable(manager, artifact: dict, service: dict) -> tuple[bool, str]:
    """恢复时核验旧分享链接是否仍可复用；只认可达且有文件线索。"""
    from training.executor import TestFile, verify_share_link

    share = str(artifact.get("share_url") or "")
    if not share:
        return False, "NO_SHARE_URL"
    tf = TestFile(
        path="",
        filename=str(artifact.get("filename") or ""),
        size_bytes=int(artifact.get("size_bytes") or 0),
        sha256=str(artifact.get("sha256_original") or ""),
        token="",
    )
    try:
        check = verify_share_link(
            manager, share, test_file=tf, entry_url=service["url"], timeout_ms=20_000
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"VERIFY_ERROR:{type(exc).__name__}"
    if not check.get("reachable"):
        return False, f"HTTP_{check.get('status') or 0}"
    if check.get("password_field"):
        return False, "PASSWORD_REQUIRED"
    if check.get("filename_found") or check.get("download_entry"):
        return True, "OK"
    return False, "NO_FILE_EVIDENCE"


def _detail_from_upload(base: dict, up: dict) -> dict:
    """把上传结果的页面语言与生成来源并入 detail，供批次统计拆分。

    plan 批次用 ``observation.detected_language`` / ``upload.source``；
    full 批次此前两者都缺，整批被统计成 unknown。
    """
    observation = up.get("observation") or {}
    sequence = up.get("sequence") or {}
    out = dict(base)
    language = observation.get("detected_language") or ""
    if language:
        out["language"] = language
        out["observation"] = {**(out.get("observation") or {}),
                              "language": language,
                              "lang": observation.get("lang", "")}
    if sequence:
        out["upload"] = {
            **(out.get("upload") or {}),
            "source": sequence.get("source", ""),
            "steps": sequence.get("steps", 0),
            "version": sequence.get("version", 0),
            "save_action": sequence.get("save_action", ""),
        }
    # F-08-04：规划期判断随上传结果一起进 batch item detail（run_summary 同源）
    planning = up.get("planning") or {}
    if planning:
        out["planning"] = planning
    # F-08-11 / F-08-09：分享页探测结论与登录模态证据也带进批次明细
    if up.get("share_probe"):
        out["share_probe"] = up["share_probe"]
    if up.get("login_modal"):
        out["login_modal"] = up["login_modal"]
    # T22（F-R7-08）：重观察记录也进批次明细，导出/报告可以直接引用
    reobserve = (up.get("execution") or {}).get("reobserve") or up.get("reobserve")
    if reobserve:
        out["reobserve"] = reobserve
    return out


def run_batch_full(args: argparse.Namespace) -> int:
    """批量完整训练：上传 + 下载校验；每站/每阶段写检查点。"""
    from training.executor import train_download, train_upload

    loaded = _load_for_batch(args)
    _print_input_brief(loaded, show=0)
    if not loaded.services:
        raise InputError("没有加载到任何有效站点", "检查清单内容或去掉筛选条件")

    store, run_dir = _batch_setup(args, "full")

    resume_id = _resolve_resume(args, store, "full")
    limit = args.limit if args.limit is not None else (None if resume_id else 5)
    targets = parse_targets(args.only or "", args.only_file or "")
    batch_id, items, meta = _open_or_resume_batch(
        args, store, "full", loaded, run_dir, targets, limit
    )
    batch = store.get_batch(batch_id) or {}
    if batch.get("run_dir"):
        run_dir = Path(batch["run_dir"])
    checkpoint_path = run_dir / "batch_checkpoint.json"
    summary_path = run_dir / "batch_summary.json"

    if not items:
        print("[批次] 没有需要处理的站点（可能全部已完成或没有失败项）")
        _finalize_batch(store, batch_id, summary_path, meta)
        return 0

    from training.analyzer import Planner, llm_stats, llm_task_counts
    from training.browser import SessionManager

    planner = Planner.from_config(plan_rounds=getattr(args, "plan_rounds", 2))
    service_map = _load_keys(services_from_batch(store, batch_id) or loaded.services)
    for service in loaded.services:
        service_map.setdefault(service["url"], service)

    def _source_of_artifact(artifact: dict) -> dict:
        """复用旧 artifact 时回查当初生成它的上传 run 的序列来源。"""
        run = store.get_run((artifact or {}).get("run_id") or "") or {}
        sequence_id = run.get("sequence_id") or ""
        sequence = store.get_sequence(sequence_id) if sequence_id else None
        source = getattr(sequence, "source", "") if sequence else ""
        return {"upload": {"source": source, "reused_from_run": run.get("run_id", "")}}

    def work(item: dict, attempt: int, manager) -> dict:
        service = service_map.get(item["entry_url"]) or {
            "url": item["entry_url"], "domain": item["domain"],
            "source_row": item["source_row"] or 0,
        }
        service_id = store.upsert_service(service)
        detail: dict = {"attempt": attempt}
        # 复用路径不经过上传，语言从 services 取（上传成功时会写回该字段）；
        # 生成来源从旧 artifact 对应的上传 run 反查，避免复用项掉进 unknown。
        known = store.get_service(service_id) or {}
        if known.get("language"):
            detail["language"] = known["language"]
            detail["observation"] = {"language": known["language"]}
        reason = ""

        artifact_id = item.get("artifact_id") or ""
        artifact = store.get_artifact(artifact_id) if artifact_id else None
        if artifact and store.artifact_downloaded(artifact_id):
            return {
                "status": "downloaded", "stage": "reuse",
                "service_id": service_id,
                "artifact_id": artifact_id,
                "share_url": artifact.get("share_url", ""),
                "detail": {**detail, "reused_artifact": True, "already_downloaded": True,
                           **_source_of_artifact(artifact)},
            }

        if artifact and artifact.get("share_url"):
            usable, why = _artifact_reusable(manager, artifact, service)
            if usable:
                down = train_download(
                    service, artifact, manager=manager, store=store, planner=planner,
                    run_dir=run_dir, output_dir=run_dir.parent.parent,
                    timeout_ms=int(args.download_timeout * 1000),
                )
                if down["status"] == "succeeded":
                    return {
                        "status": "downloaded", "stage": "reuse",
                        "service_id": service_id,
                        "artifact_id": artifact_id,
                        "share_url": artifact.get("share_url", ""),
                        "download_run_id": down.get("run_id", ""),
                        "detail": {**detail, "reused_artifact": True,
                                   "download": down.get("status"),
                                   **_source_of_artifact(artifact)},
                    }
                if down.get("error_code") in {"NETWORK_ERROR", "TIMEOUT"}:
                    return {
                        "status": "failed", "stage": "download",
                        "service_id": service_id,
                        "artifact_id": artifact_id,
                        "share_url": artifact.get("share_url", ""),
                        "download_run_id": down.get("run_id", ""),
                        "error_code": down.get("error_code", ""),
                        "error": down.get("error", ""),
                        "detail": {**detail, "reused_artifact": True,
                                   **_source_of_artifact(artifact)},
                    }
                reason = f"复用下载失败({down.get('error_code')})"
            else:
                reason = f"旧链接不可用({why})"
        elif artifact:
            reason = "旧记录缺少分享链接"

        up = train_upload(
            service, test_file=args.test_file or "",
            manager=manager, store=store, planner=planner, run_dir=run_dir,
            output_dir=run_dir.parent.parent,
            link_timeout_ms=int(args.link_timeout * 1000),
            # T21：full 批次允许「选完文件后重观察一次」再挑提交（只观察，不二次选文件）
            allow_reobserve=True,
        )
        # 语言/来源随上传结果一起写进 detail；后面的成功/失败分支都复用这份 detail
        detail = _detail_from_upload(detail, up)
        if up["status"] != "succeeded":
            status = "blocked" if up["status"] in ("blocked", "no_upload_entry") else "failed"
            return {
                "status": status, "stage": "upload",
                "service_id": service_id,
                "upload_run_id": up.get("run_id", ""),
                "artifact_id": up.get("artifact_id", ""),
                "share_url": up.get("share_url", ""),
                "error_code": up.get("error_code", ""),
                "error": up.get("error", ""),
                "detail": {**detail, "reupload_reason": reason or "首次上传",
                           "previous_artifact_id": artifact_id or ""},
            }

        new_artifact_id = up.get("artifact_id", "")
        if reason and new_artifact_id:
            store.append_artifact_note(new_artifact_id, f"批次恢复重新上传：{reason}")
        # 上传成功、下载尚未开始时先落一次检查点：进程若在此中断，
        # 恢复能看到 artifact/share_url，先核验复用而不是无条件重传。
        stage_detail = {
            **detail,
            "reused_artifact": False,
            "reupload_reason": reason or "首次上传",
            "previous_artifact_id": artifact_id or "",
        }
        store.update_batch_item(
            batch_id,
            item["entry_url"],
            status="uploaded",
            stage="upload",
            attempts=attempt,
            service_id=service_id,
            upload_run_id=up.get("run_id", ""),
            download_run_id=None,
            artifact_id=new_artifact_id,
            share_url=up.get("share_url", ""),
            error_code=None,
            error="",
            detail_json=json.dumps(stage_detail, ensure_ascii=False),
            finished_at=None,
        )
        write_checkpoint(store, batch_id, checkpoint_path)
        artifact = store.get_artifact(new_artifact_id) if new_artifact_id else None
        down = train_download(
            service, artifact, manager=manager, store=store, planner=planner,
            run_dir=run_dir, output_dir=run_dir.parent.parent,
            timeout_ms=int(args.download_timeout * 1000),
        )
        if down["status"] == "succeeded":
            return {
                "status": "downloaded", "stage": "download",
                "service_id": service_id,
                "upload_run_id": up.get("run_id", ""),
                "download_run_id": down.get("run_id", ""),
                "artifact_id": new_artifact_id,
                "share_url": up.get("share_url", ""),
                "detail": {**detail, "reused_artifact": False,
                           "reupload_reason": reason or "首次上传",
                           "previous_artifact_id": artifact_id or "",
                           "download": "succeeded"},
            }
        return {
            "status": "failed", "stage": "download",
            "service_id": service_id,
            "upload_run_id": up.get("run_id", ""),
            "download_run_id": down.get("run_id", ""),
            "artifact_id": new_artifact_id,
            "share_url": up.get("share_url", ""),
            "error_code": down.get("error_code", ""),
            "error": down.get("error", ""),
            "detail": {**detail, "reused_artifact": False,
                       "reupload_reason": reason or "首次上传",
                       "previous_artifact_id": artifact_id or ""},
        }

    def make_worker():
        """每站独立浏览器会话；并发时各任务互不共享页面。"""
        manager = SessionManager()
        totals: dict[str, dict] = {}

        def worker(item: dict, attempt: int) -> dict:
            with llm_task_counts() as counts:
                result = work(item, attempt, manager)
            bucket = totals.setdefault(
                item["entry_url"], {"llm_calls": 0, "llm_errors": 0}
            )
            bucket["llm_calls"] += counts.calls
            bucket["llm_errors"] += counts.failures + counts.budget_rejected
            detail = dict(result.get("detail") or {})
            detail["llm_calls"] = bucket["llm_calls"]
            detail["llm_errors"] = bucket["llm_errors"]
            result["detail"] = detail
            return result

        return worker, manager.close

    print(f"[批次] {batch_id}：执行 {len(items)} 项；重试上限 {args.retry} 次；"
          f"并发 {args.concurrency}")
    runlog.emit("batch", "start", f"开始批次 {batch_id}",
                run_id=batch_id, stage="mode=full")
    llm_before = llm_stats()
    result = execute_batch(
        store=store, batch_id=batch_id, items=items, worker_factory=make_worker,
        checkpoint_path=checkpoint_path,
        max_attempts=max(1, args.retry + 1),
        retry_delay=args.retry_delay, interval=args.delay, force=args.force,
        concurrency=args.concurrency, logger=runlog.active(),
    )
    accounting = _llm_accounting(store, batch_id, llm_before, llm_stats())
    store.update_batch_options(batch_id, llm_accounting=accounting)

    summary = checkpoint_payload(store, batch_id)
    summary["selection"] = meta
    summary["llm_accounting"] = accounting
    summary["summary_path"] = str(summary_path)
    summary["checkpoint_path"] = str(checkpoint_path)
    _write_json(summary_path, summary)

    final_items = store.batch_items(batch_id)
    for index, item in enumerate(final_items, start=1):
        _print_batch_line(index, len(final_items), item)
    print(f"[批次] 状态={result['status']}；计数={result['counts']}")
    print(f"[对账] 全局调用增量={accounting['global_calls_delta']}；"
          f"站点计数之和={accounting['task_calls_sum']}；"
          f"{'一致' if accounting['calls_match'] else '不一致（见 batch_stats）'}")
    print(f"[批次] 检查点: {checkpoint_path}")
    _write_stats(store, batch_id, run_dir, meta)
    runlog.emit("batch", result["status"], f"批次结束，计数={result['counts']}",
                run_id=batch_id, stage="finish")
    if result["status"] in ("partial", "interrupted"):
        print(f"[批次] 恢复: python -m training.train --mode full --batch --resume {batch_id}")
    return 0


def run_stats(args: argparse.Namespace) -> int:
    """从数据库重算批次统计；不启动浏览器、不重跑站点。"""
    from training import store as store_module

    if args.output_dir:
        set_output_dir(args.output_dir)
    db = Path(CONFIG["db_path"])
    if not db.is_file():
        raise InputError(
            f"数据库不存在: {db}",
            "批次统计与创建批次时使用同一个 --output-dir",
        )
    store_module.init_db(backup_history=False)

    batch_id = args.resume or ""
    if batch_id in ("", "latest"):
        batch = store_module.latest_batch()
        if not batch:
            raise InputError("没有可统计的批次", "先运行 --mode plan/full --batch")
        batch_id = batch["batch_id"]
    batch = store_module.get_batch(batch_id)
    if not batch:
        raise InputError(f"批次不存在: {batch_id}", "用默认（最近）或检查 --resume 的 batch_id")

    stats = summarize_batch(store_module, batch_id)
    run_dir = Path(batch.get("run_dir") or Path(CONFIG["output_dir"]) / "runs" / batch_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    json_path = run_dir / f"batch_stats_{stamp}.json"
    md_path = run_dir / f"batch_stats_{stamp}.md"
    _write_json(json_path, stats)
    md_path.write_text(render_markdown(stats), encoding="utf-8")
    print(render_markdown(stats))
    print(f"[统计] JSON: {json_path}")
    print(f"[统计] Markdown: {md_path}")
    return 0


def run_plan(args: argparse.Namespace) -> int:
    if args.batch:
        return run_batch_plan(args)

    result = _load(args)
    _print_input_brief(result, show=args.show)
    if not result.services:
        raise InputError("没有加载到任何有效站点", "检查清单内容或去掉 --url/--limit 限制")
    if args.explore and not args.test_file:
        raise InputError(
            "--explore 需要同时给出 --test-file",
            "探索会真的选中文件以触发后续按钮，可能造成站点侧上传",
        )

    _check_browser_deps()
    _check_llm_deps()

    if args.output_dir:
        set_output_dir(args.output_dir)
    output_dir = ensure_output_dir()

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    run_dir = output_dir / "runs" / run_id
    plans_dir = run_dir / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)

    # 延迟导入：只有真正要规划/写库时才加载 store 与浏览器
    from training import store
    from training.browser import SessionManager

    db_report = store.init_db()
    _print_db_report(db_report)

    print(f"[运行] run_id={run_id}")
    print(f"[运行] 数据库: {CONFIG['db_path']}")
    print(f"[运行] 输出目录: {run_dir}")
    print(
        "[运行] 模式: plan（仅规划；LLM: {}）".format(
            "启用" if CONFIG.get("llm_enabled") else "规则兜底"
        )
    )

    manager = SessionManager()
    results: list[dict] = []
    started_at = datetime.now().isoformat(timespec="seconds")
    try:
        for index, service in enumerate(result.services, start=1):
            r = train_one(
                manager, service, plans_dir, store,
                explore=args.explore, test_file=args.test_file or "",
                plan_rounds=getattr(args, "plan_rounds", 2),
            )
            results.append(r)
            up, down = r["upload"], r["download"]
            print(
                f"[{index:>3}/{len(result.services)}] {r['status']:<16} "
                f"{r['domain']:<28} up=v{up.get('version', 0)}({up.get('save_action', '-')}) "
                f"down=v{down.get('version', 0)}({down.get('save_action', '-')}) "
                f"{r['elapsed']:>5.1f}s  {r['error'][:48]}"
            )
            if args.delay:
                time.sleep(args.delay)
    finally:
        manager.close()

    browser_stats = manager.stats()  # 关闭后再取，确认没有遗留会话/浏览器
    save_actions: dict[str, int] = {}
    for r in results:
        for key in ("upload", "download"):
            action = r[key].get("save_action", "")
            if action:
                save_actions[action] = save_actions.get(action, 0) + 1

    upload_sources: dict[str, int] = {}
    download_skips: dict[str, int] = {}
    languages: dict[str, int] = {}
    for r in results:
        src = r["upload"].get("source", "")
        if src:
            upload_sources[src] = upload_sources.get(src, 0) + 1
        skip = r["download"].get("skip_reason", "")
        if skip:
            download_skips[skip] = download_skips.get(skip, 0) + 1
        lang = r.get("observation", {}).get("detected_language", "")
        if lang:
            languages[lang] = languages.get(lang, 0) + 1

    counts = {
        "attempted": len(results),
        "page_ok": sum(1 for r in results if r["status"] != "page_error"),
        "upload_plan_generated": sum(1 for r in results if r["upload"].get("steps", 0) > 0),
        "download_plan_generated": sum(1 for r in results if r["download"].get("steps", 0) > 0),
        "no_upload_entry": sum(1 for r in results if r["status"] == "no_upload_entry"),
        "invalid_plan": sum(1 for r in results if r["status"] == "invalid_plan"),
        "page_error": sum(1 for r in results if r["status"] == "page_error"),
        # Step3 观察侧的事实，便于判断“没找到上传框”是真没有还是看不进去
        "pages_with_iframe": sum(1 for r in results if r.get("observation", {}).get("frames")),
        "pages_with_popup": sum(1 for r in results if r.get("observation", {}).get("popups")),
        "with_warnings": sum(1 for r in results if r.get("observation", {}).get("warnings")),
        "with_unsupported": sum(1 for r in results if r.get("observation", {}).get("unsupported")),
        # Step4 规划侧：来源与跳过原因分开计，不合成一个“成功”
        "navigated_to_inner_page": sum(
            1 for r in results if r.get("upload", {}).get("navigation")
        ),
    }

    summary = {
        "schema": "training_run_summary/step4",
        "mode": MODE_PLAN,
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "input": {
            "file": result.source_file,
            "sheet": result.sheet,
            "header_row": result.header_row,
            "counts": result.counts,
            "skipped_by_reason": result.skipped_by_reason(),
            "skipped": [item.__dict__ for item in result.skipped],
            "duplicates": [item.__dict__ for item in result.duplicates],
        },
        "scope": {
            "only_url": args.only_url,
            "limit": args.limit,
            "explore": bool(args.explore),
            "test_file": args.test_file or "",
        },
        "counts": counts,
        "save_actions": save_actions,
        "upload_sources": upload_sources,
        "download_skips": download_skips,
        "languages": languages,
        "browser": browser_stats,
        "database": {
            "db_path": CONFIG["db_path"],
            "legacy_found": db_report.get("legacy_found", False),
            "migrated": db_report.get("migrated", False),
            "backup": db_report.get("backup", ""),
            "schema_version": db_report.get("schema_version"),
        },
        "note": (
            "规划模式：只生成上传次序表（status=generated），未上传文件、未下载、未做哈希校验。"
            "upload_plan_generated 仅表示生成了步骤；下载计划必须基于真实分享页，"
            "首页阶段统一跳过（download_skips 记录原因），由 Step6 用分享链接重新规划。"
        ),
        "db": store.stats(),
        "results": results,
    }
    summary_path = run_dir / "run_summary.json"
    _write_json(summary_path, summary)

    print(
        "\n[完成] 尝试 {attempted}；页面正常 {page_ok}；"
        "生成上传计划 {upload_plan_generated}；生成下载计划 {download_plan_generated}；"
        "无上传入口 {no_upload_entry}；计划非法 {invalid_plan}；页面错误 {page_error}".format(
            **counts
        )
    )
    print(f"[完成] 入库动作: {save_actions}")
    print(f"[完成] 未上传/未下载/未校验；摘要: {summary_path}")
    return 0


def _print_db_report(report: dict) -> None:
    if report.get("migrated"):
        print(f"[迁移] 检测到 Step1 旧库，已迁移到 schema v{report.get('schema_version')}")
        print(f"[迁移] 备份: {report.get('backup') or '(未生成)'}")
        print(
            "[迁移] 服务 {services_migrated} 条；次序表 {sequences_migrated} 条"
            "（校验问题 {sequences_invalid}、孤立 {orphan_sequences}）".format(**report)
        )


# --------------------------------------------------------------------------- #
# 导出
# --------------------------------------------------------------------------- #
def run_export(args: argparse.Namespace) -> int:
    """从数据库重新导出，不重新规划、不启动浏览器。"""
    if args.output_dir:
        set_output_dir(args.output_dir)

    from training import store

    report = store.init_db(backup_history=True)
    _print_db_report(report)

    if args.export_dir:
        out = Path(args.export_dir).expanduser()
        if not out.is_absolute():
            out = (Path.cwd() / out).resolve()
    else:
        out = Path(CONFIG["output_dir"]) / "exports" / datetime.now().strftime("%Y%m%d-%H%M%S")

    manifest = store.export_sequences(out, service_id=args.service_id)
    print(f"[导出] 目录: {out}")
    print(f"[导出] 次序表 {manifest['count']} 份（JSON + markdown 四列表）；manifest.json 已写入")
    for item in manifest["files"][:10]:
        flag = "current" if item["is_current"] else "history"
        print(
            f"        {item['seq_type']:<8} v{item['version']:<3} {item['status']:<9} "
            f"{flag:<8} {Path(item['file']).name}"
        )
    if manifest["count"] > 10:
        print(f"        其余 {manifest['count'] - 10} 份见 manifest.json")
    return 0


# --------------------------------------------------------------------------- #
# 真实上传（Step5）
# --------------------------------------------------------------------------- #
def _compact_execution(execution: dict) -> dict:
    """摘要里不放整份步骤日志（完整日志在 evidence/execution.json）。"""
    steps = execution.get("steps") or []
    failed = next((s for s in steps if not s.get("ok")), None)
    return {
        "ok": execution.get("ok"),
        "status": execution.get("status"),
        "error_code": execution.get("error_code", ""),
        "error": execution.get("error", ""),
        "step_count": len(steps),
        "failed_step": failed,
        "elapsed_ms": execution.get("elapsed_ms", 0),
    }


def _load_plan_file(path: str):
    from training.models import OperationSequence

    plan_path = Path(path).expanduser()
    if not plan_path.is_file():
        raise InputError(f"次序表文件不存在: {plan_path}", "先用 --mode plan 生成并导出上传计划")
    try:
        seq = OperationSequence.from_json(plan_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise InputError(
            f"无法解析次序表: {plan_path} ({type(exc).__name__}: {exc})",
            "只接受 training/models.py 导出的 JSON",
        ) from exc
    problems = seq.problems()
    if problems:
        raise InputError(
            f"次序表未通过校验: {plan_path.name}（{' / '.join(problems[:5])}）",
            "先重新导出或修复计划；未知版本/非法步骤不会被执行",
        )
    return seq


def run_execute(args: argparse.Namespace, with_download: bool = False) -> int:
    """真实上传训练；``with_download=True`` 时紧接着做下载与哈希校验（Step6）。"""
    from training import budget, store
    from training.analyzer import Planner
    from training.browser import SessionManager
    from training.executor import train_download, train_upload

    _check_browser_deps()

    if with_download and args.batch:
        return run_batch_full(args)

    # 真实上传有外部副作用（文件会真的提交到站点），不允许无边界地跑整张清单
    if not args.plan_path and not args.only_url and not args.limit:
        raise InputError(
            f"{'full' if with_download else 'execute'} 模式会真实提交文件，"
            "请用 --url 或 --limit 限定站点范围",
            "例如 --url hostize.com 或 --limit 3；批量执行在 Step8 提供",
        )

    budget.configure(args.llm_max_calls or CONFIG.get("llm_max_calls") or 0)
    planner = Planner.from_config(plan_rounds=getattr(args, "plan_rounds", 2))

    if args.output_dir:
        set_output_dir(args.output_dir)
    output_dir = ensure_output_dir()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    run_dir = output_dir / "runs" / run_id
    (run_dir / "evidence").mkdir(parents=True, exist_ok=True)

    db_report = store.init_db()
    _print_db_report(db_report)

    input_info: dict = {"file": "", "sheet": "", "counts": {}}
    if args.plan_path:
        seq = _load_plan_file(args.plan_path)
        if seq.seq_type != "upload":
            raise InputError(
                f"--plan 目前只能执行上传次序表，收到 {seq.seq_type}",
                "下载与哈希校验在 Step6 提供",
            )
        service_id = store.find_service_id(seq.site_url)
        existing = store.get_service(service_id) if service_id else None
        service = (
            {
                "url": existing["entry_url"],
                "domain": existing["domain"],
                "country": existing.get("country", ""),
                "ip": existing.get("ip", ""),
                "keyword": existing.get("search_keyword", ""),
            }
            if existing
            else {"url": seq.site_url, "domain": seq.domain}
        )
        targets = [(service, seq)]
        input_info = {"plan": str(Path(args.plan_path).resolve()), "seq_type": seq.seq_type}
    else:
        loaded = _load(args)
        _print_input_brief(loaded, show=args.show)
        if not loaded.services:
            raise InputError("没有加载到任何有效站点", "检查清单内容或去掉 --url/--limit 限制")
        targets = [(service, None) for service in loaded.services]
        input_info = {
            "file": loaded.source_file,
            "sheet": loaded.sheet,
            "header_row": loaded.header_row,
            "counts": loaded.counts,
        }

    print(f"[运行] batch_run_id={run_id}")
    print(f"[运行] 数据库: {CONFIG['db_path']}")
    print(f"[运行] 输出目录: {run_dir}")
    print(
        "[运行] 模式: {}（{}；测试文件 {}；规划器 {}）".format(
            "full：上传 + 下载校验" if with_download else "execute：真实上传",
            "上传方页面关闭后在新上下文下载" if with_download else "只上传，不下载",
            Path(args.test_file).name if args.test_file else "自动生成",
            "模型+规则（上限 {} 轮）".format(getattr(args, "plan_rounds", 2))
            if planner.model_enabled else "仅规则（无模型 key）",
        )
    )

    manager = SessionManager()
    results: list[dict] = []
    started_at = datetime.now().isoformat(timespec="seconds")
    try:
        for index, (service, seq) in enumerate(targets, start=1):
            r = train_upload(
                service,
                args.test_file or "",
                manager=manager,
                store=store,
                sequence=seq,
                planner=planner,
                run_dir=run_dir,
                output_dir=output_dir,
                entry_url=service.get("url", ""),
                link_timeout_ms=int(args.link_timeout * 1000),
                # T21：只有 full（上传+下载）才允许重观察提交；execute 保持原样
                allow_reobserve=with_download,
            )
            if with_download:
                if r.get("artifact_id"):
                    artifact = store.get_artifact(r["artifact_id"])
                    r["download"] = train_download(
                        service, artifact,
                        manager=manager, store=store,
                        planner=planner,
                        run_dir=run_dir, output_dir=output_dir,
                        timeout_ms=int(args.download_timeout * 1000),
                    )
                else:
                    r["download"] = {
                        "status": "skipped", "error_code": "NO_ARTIFACT",
                        "error": "上传未产生测试文件记录，跳过下载", "elapsed": 0.0,
                    }
            results.append(r)
            line = (
                f"[{index:>3}/{len(targets)}] up={r['status']:<14} {r['domain']:<24} "
                f"policy={r['storage_policy']:<20} "
                f"link={'yes' if r['share_link_found'] else 'no ':<3} "
                f"{r['elapsed']:>5.1f}s"
            )
            if with_download:
                down = r.get("download") or {}
                line += (
                    f" | down={down.get('status', '-'):<14} "
                    f"hash={'match' if down.get('status') == 'succeeded' else 'no'}"
                )
            print(line + f"  {r['error'][:36]}")
            if args.delay and index < len(targets):
                time.sleep(args.delay)
    finally:
        manager.close()

    browser_stats = manager.stats()

    policies: dict[str, int] = {}
    for r in results:
        policy = r.get("storage_policy", "unknown")
        policies[policy] = policies.get(policy, 0) + 1

    counts = {
        "attempted": len(results),
        # 「上传成功」= 执行完成 + 链接提取 + 新上下文可达且能看到文件线索；不含下载校验
        "upload_succeeded": sum(1 for r in results if r["status"] == "succeeded"),
        "share_link_found": sum(1 for r in results if r["share_link_found"]),
        "share_verified": sum(1 for r in results if r["share_verified"]),
        "anonymous_hosted": sum(1 for r in results if r["storage_policy"] == "anonymous_hosted"),
        "p2p_sender_online": sum(1 for r in results if r["storage_policy"] == "p2p_sender_online"),
        "blocked_auth": sum(1 for r in results if r["error_code"] == "AUTH_REQUIRED"),
        "blocked_captcha": sum(1 for r in results if r["error_code"] == "CAPTCHA_REQUIRED"),
        "blocked_payment": sum(1 for r in results if r["error_code"] == "PAYMENT_REQUIRED"),
        "link_not_found": sum(1 for r in results if r["error_code"] == "LINK_NOT_FOUND"),
        "share_link_unverified": sum(
            1 for r in results if r["error_code"] == "SHARE_LINK_NOT_VERIFIED"
        ),
        "locator_ambiguous": sum(1 for r in results if r["error_code"] == "LOCATOR_AMBIGUOUS"),
        "timeouts": sum(1 for r in results if r["error_code"] == "TIMEOUT"),
        "no_upload_entry": sum(1 for r in results if r["status"] == "no_upload_entry"),
        "page_error": sum(1 for r in results if r["status"] == "page_error"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
    }
    if with_download:
        downs = [(r.get("download") or {}) for r in results]
        counts.update({
            "download_succeeded": sum(1 for d in downs if d.get("status") == "succeeded"),
            "hash_matched": sum(1 for d in downs if d.get("status") == "succeeded"),
            "download_failed": sum(1 for d in downs if d.get("status") == "failed"),
            "link_consumed": sum(1 for d in downs if d.get("error_code") == "LINK_CONSUMED"),
            "hash_mismatch": sum(1 for d in downs if d.get("error_code") == "HASH_MISMATCH"),
            "size_mismatch": sum(1 for d in downs if d.get("error_code") == "SIZE_MISMATCH"),
            "invalid_file": sum(1 for d in downs if d.get("error_code") == "INVALID_FILE"),
            "no_download_entry": sum(1 for d in downs if d.get("error_code") == "NO_DOWNLOAD_ENTRY"),
            "download_timeouts": sum(1 for d in downs if d.get("error_code") == "TIMEOUT"),
            "one_time_link": sum(
                1 for d in downs if (d.get("link_policy") or {}).get("one_time")
            ),
            "expiring_link": sum(
                1 for d in downs if (d.get("link_policy") or {}).get("expiring")
            ),
        })

    summary = {
        "schema": "training_run_summary/step6" if with_download else "training_run_summary/step5",
        "mode": MODE_FULL if with_download else MODE_EXECUTE,
        "batch_run_id": run_id,
        "started_at": started_at,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "input": input_info,
        "scope": {"only_url": args.only_url, "limit": args.limit, "plan": args.plan_path or ""},
        "test_file": Path(args.test_file).name if args.test_file else "auto-generated",
        "counts": counts,
        "by_storage_policy": policies,
        "browser": browser_stats,
        "results": [
            {
                **{k: v for k, v in r.items() if k not in ("execution", "download")},
                "execution": _compact_execution(r.get("execution") or {}),
                **({"download": {
                    **{k: v for k, v in (r.get("download") or {}).items()
                       if k != "execution"},
                    "execution": _compact_execution(
                        (r.get("download") or {}).get("execution") or {}
                    ),
                }} if with_download else {}),
            }
            for r in results
        ],
        "note": (
            ("full 模式：上传 → 关闭上传页面 → 新上下文下载 → 字节数/SHA-256 校验。"
             "只有 hash_matched 计为下载成功；一次性链接会在下载后复核并单独标记。"
             if with_download else
             "execute 模式：真实提交测试文件并提取分享链接；share_verified 只表示"
             "新上下文能打开分享页并看到文件线索，**没有下载校验**，最终可用性由 Step6 判定。")
            + " p2p_sender_online 与匿名托管分开统计，不混入 anonymous_hosted。"
        ),
    }
    summary_path = run_dir / "run_summary.json"
    _write_json(summary_path, summary)

    print(
        "[汇总] 上传成功 {upload_succeeded}/{attempted}；链接提取 {share_link_found}；"
        "新上下文确认 {share_verified}；匿名托管 {anonymous_hosted}；P2P {p2p_sender_online}".format(**counts)
    )
    if with_download:
        print(
            "[汇总] 下载成功(哈希一致) {download_succeeded}/{attempted}；"
            "哈希不符 {hash_mismatch}；链接已消耗 {link_consumed}；"
            "一次性链接 {one_time_link}".format(**counts)
        )
    print(f"[汇总] 摘要: {summary_path}")
    ok = bool(results) and all(
        r.get("status") == "succeeded"
        and (not with_download or (r.get("download") or {}).get("status") == "succeeded")
        for r in results
    )
    return 0 if ok else EXIT_RUN_FAILED


def run_download(args: argparse.Namespace) -> int:
    """从真实分享链接下载并校验文件（Step6），复用 Step5 的测试文件记录。"""
    from training import budget, store
    from training.analyzer import Planner
    from training.browser import SessionManager
    from training.executor import service_from_artifact, train_download

    _check_browser_deps()

    budget.configure(args.llm_max_calls or CONFIG.get("llm_max_calls") or 0)
    planner = Planner.from_config(plan_rounds=getattr(args, "plan_rounds", 2))

    if args.output_dir:
        set_output_dir(args.output_dir)
    output_dir = ensure_output_dir()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    run_dir = output_dir / "runs" / run_id
    (run_dir / "evidence").mkdir(parents=True, exist_ok=True)

    db_report = store.init_db()
    _print_db_report(db_report)

    artifact: dict | None = None
    if args.artifact_id:
        artifact = store.get_artifact(args.artifact_id)
        if not artifact:
            raise InputError(
                f"找不到测试文件记录: {args.artifact_id}",
                "先用 --mode execute 上传，或检查 --artifact-id",
            )
    elif args.share_url:
        if not args.sha256:
            raise InputError(
                "--share-url 必须同时给 --sha256",
                "不知道原始哈希就无法判断下载是否正确；请从 artifacts 记录里取",
            )
        artifact = {
            "share_url": args.share_url,
            "sha256_original": args.sha256,
            "size_bytes": int(args.size or 0),
            "filename": "",
            "artifact_id": "",
        }
    elif args.only_url:
        loaded = _load(args)
        _print_input_brief(loaded, show=0)
        if not loaded.services:
            raise InputError("没有匹配到站点", "检查 --url 写法")
        service_id = store.find_service_id(loaded.services[0]["url"])
        artifact = store.latest_artifact(service_id) if service_id else None
        if not artifact:
            raise InputError(
                "该服务在库里没有可下载的测试文件记录",
                "先执行 --mode execute --url <站点>",
            )
    else:
        raise InputError(
            "download 模式需要 --artifact-id、--share-url 或 --url 之一",
            "推荐用 --artifact-id，链接与哈希都从库里取，避免手工抄错",
        )

    service = service_from_artifact(store, artifact)
    print(f"[运行] batch_run_id={run_id}")
    print(f"[运行] 数据库: {CONFIG['db_path']}")
    print(f"[运行] 输出目录: {run_dir}")
    print(f"[运行] 分享链接: {artifact.get('share_url', '')}")
    print(f"[运行] 期望 SHA-256: {str(artifact.get('sha256_original') or '')[:16]}…")
    print(
        "[运行] 规划器: {}".format(
            f"模型+规则（上限 {getattr(args, 'plan_rounds', 2)} 轮）"
            if planner.model_enabled else "仅规则（无模型 key）"
        )
    )

    manager = SessionManager()
    started_at = datetime.now().isoformat(timespec="seconds")
    try:
        result = train_download(
            service,
            artifact,
            manager=manager,
            store=store,
            planner=planner,
            run_dir=run_dir,
            output_dir=output_dir,
            artifact_id=args.artifact_id or "",
            timeout_ms=int(args.download_timeout * 1000),
        )
    finally:
        manager.close()

    counts = {
        "attempted": 1,
        "download_succeeded": 1 if result["status"] == "succeeded" else 0,
        "hash_matched": 1 if result["status"] == "succeeded" else 0,
        "hash_mismatch": 1 if result["error_code"] == "HASH_MISMATCH" else 0,
        "size_mismatch": 1 if result["error_code"] == "SIZE_MISMATCH" else 0,
        "invalid_file": 1 if result["error_code"] == "INVALID_FILE" else 0,
        "link_consumed": 1 if result["error_code"] == "LINK_CONSUMED" else 0,
        "no_download_entry": 1 if result["error_code"] == "NO_DOWNLOAD_ENTRY" else 0,
        "timeouts": 1 if result["error_code"] == "TIMEOUT" else 0,
        "failed": 1 if result["status"] == "failed" else 0,
    }
    summary = {
        "schema": "training_run_summary/step6-download",
        "mode": MODE_DOWNLOAD,
        "batch_run_id": run_id,
        "started_at": started_at,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "input": {"artifact_id": artifact.get("artifact_id", ""),
                  "share_url": artifact.get("share_url", "")},
        "counts": counts,
        "browser": manager.stats(),
        "results": [{
            **{k: v for k, v in result.items() if k != "execution"},
            "execution": _compact_execution(result.get("execution") or {}),
        }],
        "note": (
            "download 模式：新上下文进入分享页并重新规划下载；只有字节数与 SHA-256 "
            "都与原文件一致才计为成功。HTTP 200 / 文件名相同 / 拿到 HTML 页面都不算。"
        ),
    }
    summary_path = run_dir / "run_summary.json"
    _write_json(summary_path, summary)

    print(
        f"[结果] {result['status']:<14} {result['domain']:<24} "
        f"sha={'match' if result['status'] == 'succeeded' else 'no'} "
        f"{result['elapsed']:>5.1f}s  {result['error'][:60]}"
    )
    print(f"[汇总] 下载成功(哈希一致) {counts['download_succeeded']}/1；摘要: {summary_path}")
    return 0 if result["status"] == "succeeded" else EXIT_RUN_FAILED


# --------------------------------------------------------------------------- #
# 回放 / 统一实际传输（Step7）
# --------------------------------------------------------------------------- #
def _resolve_replay_service(args: argparse.Namespace, store) -> tuple[str, str]:
    """返回（service_id, domain）。允许 --service-id 或 --url（清单内匹配 + 库里存在）。"""
    if args.service_id:
        row = store.get_service(args.service_id)
        if not row:
            raise InputError(
                f"服务不存在: {args.service_id}",
                "先用 --mode plan/execute/full 训练该站点",
            )
        return args.service_id, row.get("domain", "")

    if not args.only_url:
        raise InputError(
            "回放/实际传输需要 --url 或 --service-id 指定服务",
            "例如 --mode replay --url hostize.com；"
            "从候选池随机挑站用 --mode transfer --random",
        )

    loaded = _load(args)
    _print_input_brief(loaded, show=0)
    if not loaded.services:
        raise InputError("没有匹配到站点", "检查 --url 写法")
    service = loaded.services[0]
    service_id = store.find_service_id(service["url"])
    if not service_id:
        raise InputError(
            f"站点尚未训练入库: {service['url']}",
            "先执行 --mode full --url <站点> 完成训练与哈希校验",
        )
    return service_id, service["domain"]


def run_replay(args: argparse.Namespace, *, unified: bool = False) -> int:
    """回放已验证的次序表；``unified=True`` 时支持随机候选池。"""
    from training import store
    from training.browser import SessionManager
    from training.replay import run_transfer

    _check_browser_deps()

    if args.random and not unified:
        raise InputError(
            "--random 只用于 --mode transfer",
            "回放单个服务请用 --mode replay --url <站点>；"
            "从候选池随机挑站请用 --mode transfer --random",
        )

    if args.output_dir:
        set_output_dir(args.output_dir)
    output_dir = ensure_output_dir()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    run_dir = output_dir / "runs" / run_id
    (run_dir / "evidence").mkdir(parents=True, exist_ok=True)

    db_report = store.init_db()
    _print_db_report(db_report)

    service_id = ""
    domain = ""
    random_mode = bool(unified and args.random)
    if not random_mode:
        service_id, domain = _resolve_replay_service(args, store)
    elif args.service_id or args.only_url:
        raise InputError(
            "--random 不能同时指定 --url/--service-id",
            "要么明确指定服务，要么让候选池随机挑选",
        )

    mode_label = "transfer（统一实际传输）" if unified else "replay（次序表回放）"
    print(f"[运行] batch_run_id={run_id}")
    print(f"[运行] 数据库: {CONFIG['db_path']}")
    print(f"[运行] 输出目录: {run_dir}")
    print(f"[运行] 模式: {mode_label}；模型接口: 不参与回放")
    if random_mode:
        print(
            f"[运行] 候选条件: 近 {args.since_days} 天回放通过；"
            f"大小 {args.min_size or '不限'}~{args.max_size or '不限'} 字节；"
            f"访问方式 {args.storage_policy or '不限'}"
        )

    manager = SessionManager()
    started_at = datetime.now().isoformat(timespec="seconds")
    try:
        result = run_transfer(
            store=store,
            manager=manager,
            run_dir=run_dir,
            output_dir=output_dir,
            service_id=service_id,
            random_mode=random_mode,
            file_path=args.test_file or "",
            since_days=args.since_days,
            min_size=args.min_size,
            max_size=args.max_size,
            storage_policy=args.storage_policy,
            seed=args.seed,
            link_timeout_ms=int(args.link_timeout * 1000),
            download_timeout_ms=int(args.download_timeout * 1000),
            retrain_on_failure=bool(args.retrain_on_failure),
            upload_json=args.upload_plan or "",
            download_json=args.download_plan or "",
            upload_version=args.upload_version,
            download_version=args.download_version,
        )
    finally:
        manager.close()

    upload = result.get("upload") or {}
    download = result.get("download") or {}
    retrain = result.get("retrain") or {}
    counts = {
        "attempted": 1,
        "transfer_succeeded": 1 if result["status"] == "succeeded" else 0,
        "replay_upload_succeeded": 1 if upload.get("status") == "succeeded" else 0,
        "replay_download_succeeded": 1 if download.get("status") == "succeeded" else 0,
        "hash_matched": 1 if download.get("status") == "succeeded" else 0,
        "stale_marked": sum(
            1 for part in (upload, download)
            if (part.get("sequence") or {}).get("status_after") == "stale"
        ),
        "same_file_rejected": 1 if upload.get("error_code") == "REPLAY_SAME_FILE" else 0,
        "reused_link": 1 if upload.get("error_code") == "REPLAY_REUSED_LINK" else 0,
        "link_consumed": 1 if download.get("error_code") == "LINK_CONSUMED" else 0,
        "retrain_triggered": 1 if retrain else 0,
        "retrain_succeeded": 1 if retrain.get("status") == "succeeded" else 0,
        "retrain_promoted": 1 if retrain.get("promoted") else 0,
    }
    summary = {
        "schema": "training_run_summary/step7",
        "mode": MODE_TRANSFER if unified else MODE_REPLAY,
        "batch_run_id": run_id,
        "started_at": started_at,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "selection": result.get("selection", {}),
        "counts": counts,
        "browser": manager.stats(),
        "results": [{
            "service_id": result.get("service_id", ""),
            "domain": result.get("domain", ""),
            "status": result.get("status", ""),
            "error_code": result.get("error_code", ""),
            "error": result.get("error", ""),
            "upload": {
                **{k: v for k, v in upload.items() if k != "execution"},
                "execution": _compact_execution(upload.get("execution") or {}),
            },
            "download": {
                **{k: v for k, v in download.items() if k != "execution"},
                "execution": _compact_execution(download.get("execution") or {}),
            },
            "retrain": {
                **(retrain or {}),
                "upload": _compact_upload(retrain.get("upload") or {}),
                "download": _compact_upload(retrain.get("download") or {}),
            } if retrain else {},
        }],
        "note": (
            "回放只执行已验证的次序表，不规划、不调用模型；"
            "失败会按具体步骤标 stale（is_current=0，行与证据保留），"
            "需要新版本必须显式 --retrain-on-failure，且重训通过前不会更新当前版本指针。"
            "随机模式只从近期回放通过的服务里挑，候选池与最终 service_id 都记录在本摘要。"
        ),
    }
    summary_path = run_dir / "run_summary.json"
    _write_json(summary_path, summary)

    print(
        f"[结果] {result['status']:<12} {result.get('domain', ''):<24} "
        f"up={upload.get('status', '-'):<12} down={download.get('status', '-'):<12} "
        f"{result.get('elapsed', 0):>5.1f}s  {(result.get('error') or '')[:48]}"
    )
    if result["status"] != "succeeded":
        for part_name, part in (("上传", upload), ("下载", download)):
            step = part.get("failed_step") or {}
            if step:
                print(
                    f"[失败步骤] {part_name} 第 {step.get('step')} 步 "
                    f"{step.get('action')} {step.get('selector', '')} "
                    f"{step.get('error_code', '')}"
                )
    if retrain:
        print(
            f"[重训] 状态={retrain.get('status')} promoted={retrain.get('promoted')} "
            f"（独立记录，不影响本次回放结论）"
        )
    print(
        f"[汇总] 实际传输成功 {counts['transfer_succeeded']}/1；"
        f"上传 {counts['replay_upload_succeeded']}；下载哈希一致 {counts['hash_matched']}；"
        f"标 stale {counts['stale_marked']}"
    )
    print(f"[汇总] 摘要: {summary_path}")
    return 0 if result["status"] == "succeeded" else EXIT_RUN_FAILED


def _compact_upload(payload: dict) -> dict:
    return {k: v for k, v in (payload or {}).items() if k != "execution"} | {
        "execution": _compact_execution((payload or {}).get("execution") or {})
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m training.train",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="临时文件共享服务训练入口（Step7：训练、下载校验与次序表回放）",
        epilog=(
            "示例:\n"
            "  python -m training.train --mode list --limit 5\n"
            "  python -m training.train --mode plan --url hostize.com --output-dir training/output/step5_smoke\n"
            "  python -m training.train --mode full --url hostize.com --output-dir training/output/step6_flow\n"
            "  python -m training.train --mode download --artifact-id art_xxx --output-dir training/output/step6_dl\n"
            "  python -m training.train --mode replay --url hostize.com --output-dir training/output/step7_flow\n"
            "  python -m training.train --mode transfer --random --since-days 7\n"
            "  python -m training.train --mode export --export-dir training/output/exports\n"
        ),
    )
    parser.add_argument(
        "--mode",
        choices=[MODE_LIST, MODE_PLAN, MODE_EXPORT, MODE_EXECUTE, MODE_DOWNLOAD, MODE_FULL,
                 MODE_REPLAY, MODE_TRANSFER, MODE_STATS],
        default=MODE_PLAN,
        help="list=仅加载名单；plan=仅规划（默认）；export=从库重导出；"
             "execute=真实上传；download=从分享链接下载并校验；full=上传+下载完整流程；"
             "replay=回放已验证次序表；transfer=统一实际传输（可随机选站）；"
             "stats=从库重算批次统计",
    )
    parser.add_argument("--input", dest="input_path", help="输入 xlsx 路径，默认 网址筛查_可用清单结果.xlsx")
    parser.add_argument("--sheet", help="工作表名，默认自动选择首张含 URL 列的表")
    parser.add_argument("--limit", type=int, help="最多处理 N 个站点（去重、筛选之后）")
    parser.add_argument("--url", dest="only_url", help="只处理匹配该 URL/域名的单个站点")
    parser.add_argument("--output-dir", help="输出目录，默认 training/output；数据库与 runs 都在其下")
    parser.add_argument("--delay", type=float, default=1.0, help="站点间隔秒数，默认 1.0")
    parser.add_argument("--show", type=int, default=10, help="终端预览条数，默认 10；0 表示不打印")
    parser.add_argument("--json-out", help="list 模式把名单导出到该 JSON 路径")
    parser.add_argument("--export-dir", help="export 模式的输出目录，默认 <output>/exports/<时间戳>")
    parser.add_argument("--service-id", help="export 模式只导出指定 service_id")
    parser.add_argument(
        "--explore",
        action="store_true",
        help="规划时允许选中测试文件，以捕捉「选择后出现的新按钮」（可能触发站点侧效应，默认关闭）",
    )
    parser.add_argument(
        "--test-file",
        dest="test_file",
        help="execute 模式使用的测试文件（缺省则自动生成）；--explore 时同样使用该文件",
    )
    parser.add_argument(
        "--plan",
        dest="plan_path",
        help="execute 模式直接执行导出的上传次序表 JSON（不重新规划）",
    )
    parser.add_argument(
        "--link-timeout",
        type=float,
        default=30.0,
        help="上传后等待分享链接出现（秒，默认 30）；>600 按毫秒解释",
    )
    parser.add_argument(
        "--download-timeout",
        type=float,
        default=60.0,
        help="下载动作/分享页导航的超时（秒，默认 60）；>600 按毫秒解释",
    )
    parser.add_argument(
        "--artifact-id",
        help="download 模式按测试文件记录下载（Step5 写回的 artifacts.artifact_id）",
    )
    parser.add_argument(
        "--share-url",
        help="download 模式直接给分享链接（需同时给 --sha256）",
    )
    parser.add_argument(
        "--sha256",
        help="download 模式校验用的原始 SHA-256（配合 --share-url）",
    )
    parser.add_argument(
        "--size",
        type=int,
        default=0,
        help="download 模式校验用的原始字节数（可选，配合 --share-url）",
    )
    # ---- Step7：回放 / 统一实际传输 ----
    parser.add_argument(
        "--random",
        action="store_true",
        help="transfer 模式从近期回放通过的候选池里随机选一个服务",
    )
    parser.add_argument(
        "--since-days",
        type=float,
        default=7.0,
        help="随机候选池的回放时效（天），默认 7",
    )
    parser.add_argument("--min-size", type=int, default=0, help="随机候选的最小文件字节数，0=不限")
    parser.add_argument("--max-size", type=int, default=0, help="随机候选的最大文件字节数，0=不限")
    parser.add_argument(
        "--storage-policy",
        default="anonymous_hosted",
        help="随机候选的存储形态过滤，默认 anonymous_hosted；空串=不限",
    )
    parser.add_argument("--seed", type=int, help="随机模式种子（便于复现选择结果）")
    parser.add_argument(
        "--retrain-on-failure",
        action="store_true",
        help="回放失败后显式重训（独立记录；通过前不会更新当前版本指针）",
    )
    parser.add_argument("--upload-plan", help="回放时使用明确指定的上传次序表 JSON")
    parser.add_argument("--download-plan", help="回放时使用明确指定的下载次序表 JSON")
    parser.add_argument("--upload-version", type=int, help="回放指定上传次序表版本")
    parser.add_argument("--download-version", type=int, help="回放指定下载次序表版本")
    # ---- Step8 第一阶段：批量训练与断点恢复 ----
    parser.add_argument(
        "--batch",
        action="store_true",
        help="批量模式（当前支持 plan/full）：逐站检查点、失败隔离、可恢复；"
             "未指定 --limit 时默认只跑 5 个样本",
    )
    parser.add_argument(
        "--resume",
        nargs="?",
        const="latest",
        help="恢复指定批次（省略值=latest）；恢复时不会重做已完成项",
    )
    parser.add_argument("--only", help="只跑指定列表，逗号分隔的 URL/域名")
    parser.add_argument("--only-file", help="只跑文件中的站点，每行一个 URL/域名")
    parser.add_argument("--only-failed", action="store_true", help="只跑上一批次失败/阻塞的站点")
    parser.add_argument(
        "--skip-recent",
        type=float,
        default=0.0,
        help="跳过 N 天内已通过上传+下载校验的站点；0=不跳过",
    )
    parser.add_argument("--retry", type=int, default=1, help="暂态错误重试次数，默认 1（总共 2 次）")
    parser.add_argument("--retry-delay", type=float, default=3.0, help="重试间隔秒数，默认 3")
    parser.add_argument("--force", action="store_true", help="恢复时连已完成项也重跑")
    parser.add_argument(
        "--page-timeout", type=float, default=0.0,
        help="页面默认超时（**秒**，0=用配置值 8s）；批量时对所有站点生效；>600 按毫秒解释",
    )
    parser.add_argument(
        "--nav-timeout", type=float, default=0.0,
        help="导航超时（**秒**，0=用配置值 12s）；站点响应慢时调大；>600 按毫秒解释",
    )
    # ---- Step8 第二阶段：并发、日志、模型预算 ----
    parser.add_argument(
        "--concurrency", type=int, default=1,
        help="批量并发数，默认 1（串行）；每个任务独立浏览器会话，上限 8",
    )
    parser.add_argument(
        "--log-dir",
        help="批量结构化日志目录；默认写到该批次的 run_dir/batch.log",
    )
    parser.add_argument(
        "--llm-max-calls", type=int, default=0,
        help="本次运行的模型调用上限；0=不限。超限后降级到规则并记录 LLM_BUDGET_EXCEEDED",
    )
    parser.add_argument(
        "--plan-rounds", type=int, default=2,
        help="模型规划的最多轮数 1-3（默认 2）；第一轮不合法时带失败原因再问一次",
    )
    parser.add_argument("--headed", action="store_true", help="显示浏览器窗口（调试用）")
    return parser


#: T22（F-R7-06）：四个超时参数的默认单位是**秒**；超过这个数就按毫秒解释并告警。
#: 起因：R7 重测按协议里的 `--nav-timeout 45000 --page-timeout 25000` 传参，被当成
#: 45000 秒（12.5 小时）→ plan 校验器判「单步/累计超时越界」，23 站全部 INVALID_PLAN。
TIMEOUT_MS_HINT_ABOVE = 600


def _normalize_timeout(args, attr: str, flag: str) -> None:
    """把「误按毫秒传」的值折回秒，并告警（不静默接受，也不直接失败）。"""
    value = float(getattr(args, attr, 0) or 0)
    if value > TIMEOUT_MS_HINT_ABOVE:
        setattr(args, attr, value / 1000.0)
        print(
            f"[警告] {flag} {value:g} 大于 {TIMEOUT_MS_HINT_ABOVE}，按**毫秒**解释为 "
            f"{int(value)}ms（该参数默认单位是秒；建议直接写 {value / 1000:g}）",
            file=sys.stderr,
        )


def _apply_timeouts(args) -> dict:
    """T22（F-R7-06）：归一化四个超时参数、写进 CONFIG，并打印生效值。

    返回 ``{effective_nav_ms, effective_page_ms, effective_link_ms, effective_download_ms}``。
    单独成函数是为了让 check_t22 能直接断言「45000 → 45000ms + 告警」，
    不用真跑一次批次。
    """
    for attr, flag in (
        ("nav_timeout", "--nav-timeout"),
        ("page_timeout", "--page-timeout"),
        ("link_timeout", "--link-timeout"),
        ("download_timeout", "--download-timeout"),
    ):
        _normalize_timeout(args, attr, flag)
    if getattr(args, "page_timeout", 0) and args.page_timeout > 0:
        CONFIG["page_timeout_ms"] = int(args.page_timeout * 1000)
    if getattr(args, "nav_timeout", 0) and args.nav_timeout > 0:
        CONFIG["nav_timeout_ms"] = int(args.nav_timeout * 1000)
    effective = {
        "effective_nav_ms": int(CONFIG.get("nav_timeout_ms", 12000) or 0),
        "effective_page_ms": int(CONFIG.get("page_timeout_ms", 8000) or 0),
        "effective_link_ms": int((args.link_timeout or 0) * 1000),
        "effective_download_ms": int((args.download_timeout or 0) * 1000),
    }
    CONFIG.update(effective)
    print(
        "[超时] nav={effective_nav_ms}ms page={effective_page_ms}ms "
        "link={effective_link_ms}ms download={effective_download_ms}ms".format(**effective)
    )
    return effective


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.headed:
        CONFIG["headless"] = False
    _effective = _apply_timeouts(args)

    # 任一筛选/恢复参数都隐含批次模式；批次目前只支持 plan/full
    if args.resume or args.only or args.only_file or args.only_failed or args.skip_recent > 0:
        args.batch = True
    if args.retry < 0:
        print("[错误] --retry 不能为负数", file=sys.stderr)
        return 3
    if args.batch and args.mode not in (MODE_PLAN, MODE_FULL, MODE_STATS):
        print(
            f"[错误] --batch 目前只支持 --mode plan / full / stats，收到 {args.mode}\n"
            "提示: 批量上传+下载校验请用 --mode full --batch；单站点回放/传输保持原命令",
            file=sys.stderr,
        )
        return 3
    if args.batch and args.plan_path:
        print("[错误] --batch 不能与 --plan 同时使用", file=sys.stderr)
        return 3
    if args.concurrency < 1 or args.concurrency > 8:
        print("[错误] --concurrency 取值范围 1-8（默认 1，串行）", file=sys.stderr)
        return 3
    if args.llm_max_calls < 0:
        print("[错误] --llm-max-calls 不能为负数", file=sys.stderr)
        return 3
    if args.plan_rounds < 1 or args.plan_rounds > 3:
        print("[错误] --plan-rounds 取值范围 1-3（默认 2）", file=sys.stderr)
        return 3

    try:
        if args.mode == MODE_STATS:
            return run_stats(args)
        if args.mode == MODE_LIST:
            return run_list(args)
        if args.mode == MODE_EXPORT:
            return run_export(args)
        if args.mode == MODE_EXECUTE:
            return run_execute(args)
        if args.mode == MODE_FULL:
            return run_execute(args, with_download=True)
        if args.mode == MODE_DOWNLOAD:
            return run_download(args)
        if args.mode == MODE_REPLAY:
            return run_replay(args)
        if args.mode == MODE_TRANSFER:
            return run_replay(args, unified=True)
        return run_plan(args)
    except TrainingError as exc:
        print(f"[错误] {exc.render()}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("\n[中断] 用户取消", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())

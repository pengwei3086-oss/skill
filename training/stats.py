"""批次统计口径（Step8 第二阶段）。

不再输出一个模糊的 ``success``。每个指标都写清：

- ``value``：数量；
- ``unit``：统计单位（站点/URL/次）；
- ``numerator`` / ``denominator``：分子分母，便于别人复算；
- ``note``：口径说明（为什么是这个分母）。

数据来源全部是库里已有的表，不另建统计表：

- ``batch_items``：逐站状态、阶段、attempts、error_code、detail；
- ``artifacts``：下载哈希是否通过；
- ``runs``：独立回放（``replay_upload`` / ``replay_download``）是否通过；
- ``batches.options``：选择条件、模型预算快照。

因此 ``python -m training.train --mode stats --resume <batch_id>`` 可以在事后
从数据库重算出同一份结果，不需要重跑站点。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

from training.errors import InputError

#: 视为「已完成上传」的批次项状态
UPLOAD_DONE = {"uploaded", "downloaded"}
#: 视为「生成过计划」的状态
PLAN_DONE = {"planned", "uploaded", "downloaded"}

#: 统计单位常量，避免同一指标在不同报告里换了单位
UNIT_SITE = "站点（批次项）"
UNIT_URL = "URL（去重后）"


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    if not start or not end:
        return None
    return round(max(0.0, (end - start).total_seconds()), 2)


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _metric(
    value: int,
    unit: str,
    numerator: int | None = None,
    denominator: int | None = None,
    note: str = "",
) -> dict:
    return {
        "value": int(value),
        "unit": unit,
        "numerator": int(value if numerator is None else numerator),
        "denominator": None if denominator is None else int(denominator),
        "ratio": None if not denominator else round(value / denominator, 4),
        "note": note,
    }


def _item_flags(item: dict, artifact: dict | None) -> dict:
    """把一个批次项的多种状态整理成互不矛盾的口径标记。"""
    status = item.get("status") or "pending"
    detail = item.get("detail") or {}
    share = item.get("share_url") or ""
    downloaded_ok = bool(
        artifact
        and artifact.get("downloaded_at")
        and artifact.get("download_sha256")
        and artifact.get("sha256_original")
        and artifact["download_sha256"] == artifact["sha256_original"]
    )
    return {
        "attempted": int(item.get("attempts") or 0) > 0,
        "planned": status in PLAN_DONE
        or bool(item.get("upload_run_id"))
        or bool((detail.get("upload") or {}).get("steps")),
        "uploaded": status in UPLOAD_DONE or (bool(share) and bool(item.get("artifact_id"))),
        "downloaded": status == "downloaded" or downloaded_ok,
        "failed": status == "failed",
        "blocked": status == "blocked",
        "skipped": status == "skipped",
        "unprocessed": status in ("pending", "running"),
        "reused": bool(detail.get("reused_artifact")),
        "language": str(
            (detail.get("observation") or {}).get("language")
            or detail.get("language")
            or ""
        ),
        "source": str((detail.get("upload") or {}).get("source") or ""),
        "llm_calls": int(detail.get("llm_calls") or 0),
        "llm_errors": int(detail.get("llm_errors") or 0),
        "duration": _seconds(_ts(item.get("started_at")), _ts(item.get("finished_at"))),
    }


def summarize_batch(
    store,
    batch_id: str,
    *,
    selection: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """按固定口径汇总一个批次。缺数据的指标写 ``None``/``0``，不猜。"""
    batch = store.get_batch(batch_id)
    if not batch:
        raise InputError(f"批次不存在: {batch_id}", "用 --resume latest 或检查 batch_id")

    items = store.batch_items(batch_id)
    options = dict(batch.get("options") or {})
    if selection:
        options.update(selection)

    artifacts = store.get_artifacts_by_ids([i.get("artifact_id") or "" for i in items])
    flags = {
        item["entry_url"]: _item_flags(item, artifacts.get(item.get("artifact_id") or ""))
        for item in items
    }

    service_ids = [i.get("service_id") or "" for i in items]
    since = batch.get("created_at") or ""
    replay_runs = store.runs_for_services(
        service_ids, since=since, modes=("replay_upload", "replay_download")
    )
    replay_ok: set[str] = set()
    replay_by_service: dict[str, set[str]] = defaultdict(set)
    for run in replay_runs:
        if run.get("status") == "succeeded":
            replay_by_service[run.get("service_id") or ""].add(run.get("mode") or "")
    for service_id, modes in replay_by_service.items():
        if {"replay_upload", "replay_download"} <= modes:
            replay_ok.add(service_id)

    # ---- 基础计数 -------------------------------------------------------- #
    valid_input = int(options.get("valid_input") or 0)
    # 本批范围 = 真实写进 batch_items 的站点（选中 + 主动跳过）；
    # 因 --limit 没纳入的单独算「未处理」，否则 156/3 的分母会自相矛盾。
    in_scope = len(items)
    attempted = sum(1 for f in flags.values() if f["attempted"])
    planned = sum(1 for f in flags.values() if f["planned"])
    uploaded = sum(1 for f in flags.values() if f["uploaded"])
    downloaded = sum(1 for f in flags.values() if f["downloaded"])
    replayed = len({i.get("service_id") for i in items if i.get("service_id") in replay_ok})
    failed = sum(1 for f in flags.values() if f["failed"])
    blocked = sum(1 for f in flags.values() if f["blocked"])
    skipped = sum(1 for f in flags.values() if f["skipped"])
    pending_now = sum(1 for f in flags.values() if f["unprocessed"])
    unprocessed = pending_now + int(options.get("unprocessed_by_limit") or 0)
    pending_by_limit = int(options.get("unprocessed_by_limit") or 0)

    metrics = {
        "valid_input": _metric(
            valid_input, UNIT_URL, note="清单去重后的有效 URL 数；不是本轮必须完成的量"
        ),
        "in_scope": _metric(
            in_scope,
            UNIT_SITE,
            denominator=valid_input or None,
            note="本批范围 = 写入台账的站点（选中 + 主动跳过）；上限截断计入未处理",
        ),
        "attempted": _metric(
            attempted, UNIT_SITE, denominator=in_scope or None, note="attempts>0 的批次项"
        ),
        "planned": _metric(
            planned,
            UNIT_SITE,
            denominator=attempted or None,
            note="生成过可用计划（状态 planned，或存在上传 run / 计划步骤）",
        ),
        "upload_completed": _metric(
            uploaded,
            UNIT_SITE,
            denominator=attempted or None,
            note="拿到分享链接并写入 artifact；上传失败/阻塞不计",
        ),
        "download_hash_passed": _metric(
            downloaded,
            UNIT_SITE,
            denominator=uploaded or None,
            note="下载落盘且 SHA-256 与原文件一致；不看按钮点击成功",
        ),
        "replay_passed": _metric(
            replayed,
            UNIT_SITE,
            denominator=attempted or None,
            note="本批次开始后，同一服务 replay_upload 与 replay_download 均成功",
        ),
        "failed": _metric(failed, UNIT_SITE, denominator=attempted or None, note="终态 failed"),
        "blocked": _metric(
            blocked, UNIT_SITE, denominator=attempted or None, note="需账号/验证码/付费/无上传入口"
        ),
        "skipped": _metric(
            skipped, UNIT_SITE, denominator=in_scope or None, note="按规则主动跳过（如近期限已验证）"
        ),
        "unprocessed": _metric(
            unprocessed,
            UNIT_SITE,
            denominator=valid_input or None,
            note=f"未执行站点 = 台账内 pending/running {pending_now} + 因上限未纳入 {pending_by_limit}",
        ),
    }

    rates = {
        "plan_rate": _rate(planned, attempted),
        "upload_rate": _rate(uploaded, attempted),
        "download_rate": _rate(downloaded, uploaded),
        "end_to_end_rate": _rate(downloaded, attempted),
        "replay_rate": _rate(replayed, attempted),
        "failure_rate": _rate(failed, attempted),
    }

    # ---- 拆分 ------------------------------------------------------------ #
    services: dict[str, dict] = {}

    def service_row(service_id: str) -> dict:
        if service_id not in services:
            services[service_id] = store.get_service(service_id) or {}
        return services[service_id]

    by_language: dict[str, dict] = {}
    by_source: dict[str, dict] = {}
    by_error: Counter = Counter()
    by_domain: list[dict] = []

    for item in items:
        flag = flags[item["entry_url"]]
        service_id = item.get("service_id") or ""
        language = flag["language"] or str(service_row(service_id).get("language") or "") or "unknown"
        source = flag["source"] or "unknown"
        for bucket, key in ((by_language, language), (by_source, source)):
            row = bucket.setdefault(
                key, {"attempted": 0, "uploaded": 0, "downloaded": 0, "failed": 0, "seconds": 0.0}
            )
            row["attempted"] += 1 if flag["attempted"] else 0
            row["uploaded"] += 1 if flag["uploaded"] else 0
            row["downloaded"] += 1 if flag["downloaded"] else 0
            row["failed"] += 1 if flag["failed"] else 0
            row["seconds"] = round(row["seconds"] + (flag["duration"] or 0.0), 2)

        if flag["failed"] or flag["blocked"]:
            by_error[item.get("error_code") or "UNKNOWN"] += 1

        by_domain.append(
            {
                "entry_url": item["entry_url"],
                "domain": item.get("domain") or "",
                "service_id": service_id,
                "status": item.get("status"),
                "stage": item.get("stage"),
                "attempts": int(item.get("attempts") or 0),
                "language": language,
                "source": source,
                "error_code": item.get("error_code") or "",
                "downloaded": flag["downloaded"],
                "reused": flag["reused"],
                "seconds": flag["duration"],
            }
        )

    durations = [f["duration"] for f in flags.values() if f["duration"] is not None]
    started = _ts(batch.get("created_at"))
    finished = _ts(batch.get("finished_at")) or (now or datetime.now())
    timing = {
        "wall_seconds": _seconds(started, finished),
        "item_seconds_total": round(sum(durations), 2) if durations else 0.0,
        "item_seconds_avg": round(sum(durations) / len(durations), 2) if durations else None,
        "by_language_seconds": {
            key: row["seconds"] for key, row in sorted(by_language.items())
        },
        "by_source_seconds": {
            key: row["seconds"] for key, row in sorted(by_source.items())
        },
    }

    # ---- 模型与成本 ------------------------------------------------------ #
    llm_calls = sum(f["llm_calls"] for f in flags.values())
    budget = options.get("llm_budget") or {}
    accounting = options.get("llm_accounting") or {}
    model = {
        "calls": llm_calls,
        "calls_source": "batch_items.detail.llm_calls 之和（每站任务局部计数，重试按站累计；T06）",
        "accounting": accounting or None,
        "budget": budget or {"max_calls": options.get("llm_max_calls") or None},
        "cost": "unknown",
        "cost_note": "没有账单接口，不按 token 估算成实际金额；需要时用模型供应商账单核对",
    }

    # ---- 追溯 ------------------------------------------------------------ #
    trace = {
        "batch_id": batch_id,
        "mode": batch.get("mode"),
        "status": batch.get("status"),
        "run_dir": batch.get("run_dir"),
        "input_file": batch.get("input_file"),
        "sheet": batch.get("sheet"),
        "checkpoint": "batch_checkpoint.json（同 run_dir）",
        "summary": "batch_summary.json（同 run_dir）",
        "recompute": f"python -m training.train --mode stats --resume {batch_id}",
    }

    item_counts = Counter(i.get("status") or "" for i in items)
    return {
        "batch_id": batch_id,
        "mode": batch.get("mode"),
        "status": batch.get("status"),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "unit_note": "除 valid_input 用 URL 计，其余指标一律以「站点（批次项）」为单位",
        "metrics": metrics,
        "rates": rates,
        "status_counts": dict(sorted(item_counts.items())),
        "by_language": {k: v for k, v in sorted(by_language.items())},
        "by_generation_source": {k: v for k, v in sorted(by_source.items())},
        "by_error_code": dict(by_error.most_common()),
        "by_domain": sorted(by_domain, key=lambda r: (r["domain"], r["entry_url"])),
        "timing": timing,
        "model": model,
        "trace": trace,
        "options": options,
    }


def render_markdown(stats: dict) -> str:
    """把统计结果渲染成一张能贴进报告的简表。"""
    metrics = stats["metrics"]
    lines = [
        f"# 批次统计：{stats['batch_id']}",
        "",
        f"- 模式：{stats.get('mode')}；状态：{stats.get('status')}",
        f"- 生成时间：{stats.get('generated_at')}",
        f"- 口径：{stats.get('unit_note')}",
        "",
        "| 指标 | 数量 | 单位 | 分子/分母 | 比率 | 说明 |",
        "| --- | ---: | --- | ---: | ---: | --- |",
    ]
    labels = {
        "valid_input": "有效输入",
        "in_scope": "本批范围",
        "attempted": "已尝试",
        "planned": "计划生成",
        "upload_completed": "上传完成",
        "download_hash_passed": "下载哈希通过",
        "replay_passed": "独立回放通过",
        "failed": "失败",
        "blocked": "阻塞",
        "skipped": "跳过",
        "unprocessed": "未处理",
    }
    for key, label in labels.items():
        row = metrics.get(key) or {}
        frac = (
            f"{row.get('numerator')}/{row.get('denominator')}"
            if row.get("denominator")
            else "—"
        )
        ratio = f"{row['ratio'] * 100:.1f}%" if row.get("ratio") is not None else "—"
        lines.append(
            f"| {label} | {row.get('value', 0)} | {row.get('unit', '')} | {frac} | {ratio} | {row.get('note', '')} |"
        )

    lines += ["", "## 按语言", "", "| 语言 | 已尝试 | 上传完成 | 哈希通过 | 失败 | 耗时(s) |", "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for key, row in stats["by_language"].items():
        lines.append(
            f"| {key} | {row['attempted']} | {row['uploaded']} | {row['downloaded']} | {row['failed']} | {row['seconds']} |"
        )
    if not stats["by_language"]:
        lines.append("| （无数据） | 0 | 0 | 0 | 0 | 0 |")

    lines += ["", "## 按错误原因", ""]
    if stats["by_error_code"]:
        lines += ["| 错误码 | 次数 |", "| --- | ---: |"]
        for key, count in stats["by_error_code"].items():
            lines.append(f"| {key} | {count} |")
    else:
        lines.append("无失败/阻塞项。")

    timing = stats["timing"]
    model = stats["model"]
    lines += [
        "",
        "## 耗时与模型",
        "",
        f"- 批次墙钟耗时：{timing.get('wall_seconds')} s",
        f"- 单项耗时合计/均值：{timing.get('item_seconds_total')} s / {timing.get('item_seconds_avg')} s",
        f"- 模型调用：{model.get('calls')} 次（{model.get('calls_source')}）",
        f"- 预算：{model.get('budget')}",
    ]
    accounting = model.get("accounting") or {}
    if accounting:
        lines.append(
            f"- 调用对账：全局增量 {accounting.get('global_calls_delta')} / "
            f"站点之和 {accounting.get('task_calls_sum')} → "
            f"{'一致' if accounting.get('calls_match') else '不一致'}"
        )
    lines += [
        f"- 成本：{model.get('cost')}（{model.get('cost_note')}）",
        "",
        "## 追溯",
        "",
    ]
    for key, value in stats["trace"].items():
        lines.append(f"- {key}: `{value}`")
    lines.append("")
    return "\n".join(lines)


def summarize_all_batches(store, mode: str = "full", limit: int = 5) -> list[dict]:
    """按时间倒序取最近几个批次做对比（供报告使用）。"""
    conn = store.connect()
    try:
        rows = conn.execute(
            "SELECT batch_id FROM batches WHERE mode=? ORDER BY created_at DESC LIMIT ?",
            (mode, int(limit)),
        ).fetchall()
    finally:
        conn.close()
    return [summarize_batch(store, row["batch_id"]) for row in rows]

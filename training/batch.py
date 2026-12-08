"""批量训练的第一阶段：样本筛选、逐站检查点、失败隔离与恢复。

本模块不做统计报表，也不做结构化日志（第二阶段）；只保证：

- 从清单或上一批次里选出本轮要跑的站点（单站 / 指定列表 / 上限 / 仅失败项 / 跳过近期已验证）；
- 一次只跑一个站点（默认串行），单站异常不会中断整批；
- 每个阶段结束都把状态写进 ``batches`` / ``batch_items``，并同步一份
  ``batch_checkpoint.json``；
- 恢复时按检查点跳过已完成的站点，结果不明的上传先核验旧分享链接，
  能复用就继续下载，不能复用才重新上传并记录原因。

所有数据库写入都走 ``training.store``，批次模块不直接拼 SQL。
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from training.errors import InputError
from training.loader import _match_target

#: 可以有限重试的暂态错误；账号/验证码/付费/定位失败等不在其中
TRANSIENT_CODES = frozenset(
    {"NETWORK_ERROR", "TIMEOUT", "EXECUTION_ERROR", "UNEXPECTED_ERROR"}
)

#: 各模式的“这一项已经完成”状态
SUCCESS_STATUS = {
    "plan": {"planned"},
    "full": {"downloaded"},
}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


_HEAD_CACHE: dict[str, str] = {}


def _git_head() -> str:
    """本批实际 HEAD（T13 / 协议 §8）。

    基线写死在协议里只是「上一次核对的快照」，代码一改就对不上；批次侧每次
    真去读一遍，检查点里带着 hash，事后才能说清这批跑的是哪版代码。
    读不到（非 git 目录、没有 git）返回空串，不阻断批次。
    """
    if "head" in _HEAD_CACHE:
        return _HEAD_CACHE["head"]
    head = ""
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except Exception:  # noqa: BLE001 - 取 HEAD 失败不影响跑批
        head = ""
    _HEAD_CACHE["head"] = head
    return head


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _service_from_item(item: dict) -> dict:
    entry = item["entry_url"]
    return {
        "url": entry,
        "original_url": entry,
        "domain": item.get("domain") or urlsplit(entry).netloc,
        "host": urlsplit(entry).hostname or "",
        "ip": "",
        "country": "",
        "serial": str(item.get("source_row") or ""),
        "keyword": "",
        "merge_source": "",
        "source_file": "",
        "source_sheet": "",
        "source_row": item.get("source_row") or 0,
        "service_id": item.get("service_id") or "",
    }


def services_from_batch(store, batch_id: str) -> list[dict]:
    """把批次项还原成服务字典；有 service_id 时补上库里的域名/国家。"""
    items = store.batch_items(batch_id)
    services: list[dict] = []
    for item in items:
        service = _service_from_item(item)
        row = store.get_service(service["service_id"]) if service["service_id"] else None
        if row:
            service.update(
                url=row["entry_url"],
                domain=row["domain"] or service["domain"],
                country=row.get("country", ""),
                ip=row.get("ip", ""),
                keyword=row.get("search_keyword", ""),
            )
        services.append(service)
    return services


def parse_targets(raw: str = "", path: str = "") -> list[str]:
    """解析 ``--only``（逗号分隔）与 ``--only-file``（每行一个）。"""
    targets: list[str] = []
    if raw:
        targets.extend(part.strip() for part in raw.split(",") if part.strip())
    if path:
        file = Path(path).expanduser()
        if not file.is_file():
            raise InputError(f"指定列表文件不存在: {file}", "检查 --only-file 路径")
        for line in file.read_text(encoding="utf-8", errors="ignore").splitlines():
            text = line.strip()
            if text and not text.startswith("#"):
                targets.append(text)
    return list(dict.fromkeys(targets))


def _filter_targets(services: list[dict], targets: list[str]) -> list[dict]:
    if not targets:
        return services
    matched: list[dict] = []
    missed: list[str] = []
    for target in targets:
        # 先精确匹配；只有没有精确命中时才退回前缀，避免 "a.com" 误吃 "a.com.evil"
        hits = [s for s in services if _match_target(s, target)[0]]
        if not hits:
            hits = [s for s in services if _match_target(s, target)[1]]
        if not hits:
            missed.append(target)
            continue
        for service in hits:
            if service not in matched:
                matched.append(service)
    if missed:
        raise InputError(
            f"指定列表中有 {len(missed)} 项没有匹配到站点: {', '.join(missed[:5])}",
            "先运行 --mode list 查看可用 URL/域名；指定列表不会静默跳过",
        )
    return matched


def select_for_batch(
    loaded,
    store,
    *,
    mode: str,
    resume_batch_id: str = "",
    targets: list[str] | None = None,
    only_failed: bool = False,
    skip_recent_days: float = 0,
    limit: int | None = None,
    force: bool = False,
) -> tuple[list[dict], list[dict], dict]:
    """选出本轮要处理的站点。

    返回 ``(selected, skipped, meta)``：

    - ``selected``：要执行的站点；
    - ``skipped``：本轮明确跳过的站点（仅 ``skip-recent``，会写成 ``skipped`` 检查点）；
    - ``meta``：来源、批次、过滤条件与实际数量。
    """
    targets = targets or []
    source_batch = ""
    if resume_batch_id:
        batch = store.get_batch(resume_batch_id)
        if not batch:
            raise InputError(f"批次不存在: {resume_batch_id}", "用 --resume latest 或检查 batch_id")
        if batch["mode"] != mode:
            raise InputError(
                f"批次 {resume_batch_id} 的模式是 {batch['mode']}，不能按 {mode} 恢复",
                "恢复时保持 --mode 与创建批次时一致",
            )
        items = store.batch_items(resume_batch_id)
        base = services_from_batch(store, resume_batch_id)
        if only_failed:
            failed_urls = {
                item["entry_url"] for item in items
                if item["status"] in ("failed", "blocked")
            }
            base = [s for s in base if s["url"] in failed_urls]
        elif not force:
            done = SUCCESS_STATUS.get(mode, set())
            done_urls = {item["entry_url"] for item in items if item["status"] in done}
            base = [s for s in base if s["url"] not in done_urls]
        source_batch = resume_batch_id
    else:
        base = list(loaded.services)
        if only_failed:
            previous = store.latest_batch(mode)
            if not previous:
                raise InputError(
                    "--only-failed 需要至少一个历史批次",
                    "先运行一次 --batch；或用 --resume <batch_id> --only-failed",
                )
            source_batch = previous["batch_id"]
            failed_urls = {
                item["entry_url"] for item in store.batch_items(previous["batch_id"])
                if item["status"] in ("failed", "blocked")
            }
            if not failed_urls:
                base = []
            else:
                base = [s for s in base if s["url"] in failed_urls]
                # 清单可能已经变化：历史失败项不在本轮输入里时，从批次记录还原
                known = {s["url"] for s in base}
                restored = [
                    s for s in services_from_batch(store, previous["batch_id"])
                    if s["url"] in failed_urls and s["url"] not in known
                ]
                base.extend(restored)

    base = _filter_targets(base, targets)

    skipped: list[dict] = []
    if skip_recent_days > 0:
        recent = store.recently_verified_service_ids(skip_recent_days)
        remaining: list[dict] = []
        for service in base:
            service_id = service.get("service_id") or store.find_service_id(service["url"])
            if service_id and service_id in recent:
                skipped.append({**service, "skip_reason": "RECENTLY_VERIFIED"})
            else:
                remaining.append(service)
        base = remaining

    total = len(base) + len(skipped)
    if limit is not None:
        if limit < 1:
            raise InputError("--limit 必须是正整数", "例如 --limit 5")
        if len(base) > limit:
            meta_unprocessed = len(base) - limit
            base = base[:limit]
        else:
            meta_unprocessed = 0
    else:
        meta_unprocessed = 0

    meta = {
        "source_batch": source_batch,
        "targets": targets,
        "only_failed": bool(only_failed),
        "skip_recent_days": skip_recent_days,
        "limit": limit,
        "force": bool(force),
        "valid_input": len(getattr(loaded, "services", []) or []),
        "in_scope": total,
        "selected": len(base),
        "skipped_recent": len(skipped),
        "unprocessed_by_limit": meta_unprocessed,
    }
    return base, skipped, meta


def should_skip_item(item: dict, mode: str, force: bool = False) -> bool:
    if force:
        return False
    if item["status"] in SUCCESS_STATUS.get(mode, set()):
        return True
    if item["status"] == "skipped" and (item.get("detail") or {}).get("skip_reason"):
        return True
    return False


def should_retry(result: dict, attempts: int, max_attempts: int) -> bool:
    """只对暂态错误做有限重试；账号/验证码/付费/定位失败不反复重试。"""
    if attempts >= max_attempts:
        return False
    if result.get("status") != "failed":
        return False
    return (result.get("error_code") or "") in TRANSIENT_CODES


def checkpoint_payload(store, batch_id: str) -> dict:
    batch = store.get_batch(batch_id) or {}
    items = store.batch_items(batch_id)
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {
        "batch_id": batch_id,
        "head": _git_head(),
        "mode": batch.get("mode", ""),
        "status": batch.get("status", ""),
        "updated_at": _now(),
        "options": batch.get("options", {}),
        "counts": counts,
        "items": [
            {
                "entry_url": item["entry_url"],
                "service_id": item["service_id"],
                "source_row": item["source_row"],
                "domain": item["domain"],
                "status": item["status"],
                "stage": item["stage"],
                "attempts": item["attempts"],
                "artifact_id": item["artifact_id"],
                "share_url": item["share_url"],
                # 摘要里直接带上两个 run，省掉 artifact→runs 再查一跳；
                # 字段与 DB 的 batch_items 同名，恢复/追溯口径一致。
                "upload_run_id": item.get("upload_run_id") or "",
                "download_run_id": item.get("download_run_id") or "",
                "error_code": item["error_code"],
                "error": item["error"],
                "detail": item["detail"],
                "updated_at": item["updated_at"],
            }
            for item in items
        ],
    }


def write_checkpoint(store, batch_id: str, path: str | Path) -> dict:
    payload = checkpoint_payload(store, batch_id)
    _write_json(Path(path), payload)
    return payload


def _apply_result(store, batch_id: str, entry_url: str, result: dict, attempts: int) -> None:
    status = result.get("status") or "failed"
    allowed = {"planned", "uploaded", "downloaded", "failed", "blocked", "skipped"}
    if status not in allowed:
        status = "failed"
    detail = result.get("detail") or {}
    current = store.get_batch_item(batch_id, entry_url) or {}
    merged = dict(current.get("detail") or {})
    merged.update(detail)
    fields = {
        "status": status,
        "stage": result.get("stage", ""),
        "attempts": attempts,
        "service_id": result.get("service_id") or current.get("service_id"),
        "upload_run_id": result.get("upload_run_id") or current.get("upload_run_id"),
        "download_run_id": result.get("download_run_id") or current.get("download_run_id"),
        "artifact_id": result.get("artifact_id") or current.get("artifact_id"),
        "share_url": result.get("share_url") or current.get("share_url"),
        "error_code": result.get("error_code") or None,
        "error": (result.get("error") or "")[:500],
        "detail_json": json.dumps(merged, ensure_ascii=False),
    }
    if status in ("planned", "uploaded", "downloaded", "failed", "blocked", "skipped"):
        fields["finished_at"] = _now()
    store.update_batch_item(batch_id, entry_url, **fields)


def execute_batch(
    *,
    store,
    batch_id: str,
    items: list[dict],
    worker=None,
    worker_factory=None,
    checkpoint_path: str | Path,
    max_attempts: int = 2,
    retry_delay: float = 3.0,
    interval: float = 0.0,
    force: bool = False,
    concurrency: int = 1,
    logger=None,
) -> dict:
    """串行/有限并发执行批次项；单站异常被隔离，检查点逐项落库。

    ``worker(item, attempt) -> dict`` 返回统一结果结构。要么给 ``worker``（串行
    复用一个实例），要么给 ``worker_factory()``，后者返回 ``(worker, closer)``，
    每个并发任务独立一份（浏览器会话不能跨线程共享）。

    ``KeyboardInterrupt`` 会向上抛，``finally`` 把批次标成 ``interrupted``，
    当前项保持 ``running``，以便恢复时按「结果不明」处理。
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    batch = store.get_batch(batch_id) or {}
    mode = batch.get("mode", "")
    concurrency = max(1, min(int(concurrency or 1), 8))
    write_lock = threading.Lock()
    counter_lock = threading.Lock()
    state = {"executed": 0}
    completed = False
    if concurrency > 1 and worker_factory is None:
        raise ValueError("并发执行需要 worker_factory（浏览器会话不能跨线程共享）")

    def log(status: str, message: str, *, service_id: str = "", stage: str = "") -> None:
        if logger is not None:
            logger.emit(
                "batch", status, message,
                run_id=batch_id, service_id=service_id, stage=stage,
            )

    def persist(result: dict, item: dict, attempts: int) -> None:
        with write_lock:
            _apply_result(store, batch_id, item["entry_url"], result, attempts)
            write_checkpoint(store, batch_id, checkpoint_path)

    def run_item(work, item: dict) -> dict | None:
        if should_skip_item(item, mode, force):
            return None
        attempts = int(item.get("attempts") or 0)
        run_attempt = 0
        result: dict = {}
        while True:
            run_attempt += 1
            attempts += 1
            with write_lock:
                store.update_batch_item(
                    batch_id,
                    item["entry_url"],
                    status="running",
                    stage="start",
                    attempts=attempts,
                    started_at=item.get("started_at") or _now(),
                    error_code=None,
                    error="",
                    finished_at=None,
                )
                write_checkpoint(store, batch_id, checkpoint_path)
            log(
                "running",
                f"开始第 {run_attempt} 次尝试 {item.get('domain') or item['entry_url']}",
                service_id=item.get("service_id") or "",
                stage="start",
            )
            try:
                result = work(item, attempts)
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - 单站异常不能中断整批
                result = {
                    "status": "failed",
                    "stage": "exception",
                    "error_code": "UNEXPECTED_ERROR",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            persist(result, item, attempts)
            with counter_lock:
                state["executed"] += 1
            log(
                str(result.get("status") or "failed"),
                (result.get("error") or f"阶段={result.get('stage') or '-'}")[:300],
                service_id=str(result.get("service_id") or item.get("service_id") or ""),
                stage=str(result.get("stage") or ""),
            )
            # 每次恢复都重新给一份有限重试预算；attempts 仍记累计值
            if not should_retry(result, run_attempt, max_attempts):
                break
            time.sleep(max(0.0, retry_delay))
        return result

    def call_with_worker(task) -> dict | None:
        """按工厂创建独立 worker，任务结束一定关闭（异常分支也关）。"""
        if worker_factory is None:
            return task(worker)
        made = worker_factory()
        work, closer = made if isinstance(made, tuple) else (made, None)
        try:
            return task(work)
        finally:
            if closer is not None:
                try:
                    closer()
                except Exception:  # noqa: BLE001 - 关闭失败不影响结果
                    pass

    try:
        if concurrency == 1:
            for item in items:
                call_with_worker(lambda w, it=item: run_item(w, it))
                if interval > 0:
                    time.sleep(interval)
        else:
            executor = ThreadPoolExecutor(max_workers=concurrency)
            futures = []
            try:
                for item in items:
                    if should_skip_item(item, mode, force):
                        continue
                    futures.append(
                        executor.submit(
                            call_with_worker, lambda w, it=item: run_item(w, it)
                        )
                    )
                    if interval > 0:
                        time.sleep(interval)
                for future in futures:
                    future.result()
            except KeyboardInterrupt:
                for future in futures:
                    future.cancel()
                raise
            finally:
                executor.shutdown(wait=True, cancel_futures=True)
        completed = True
    finally:
        if completed:
            items_now = store.batch_items(batch_id)
            bad = [i for i in items_now if i["status"] in ("failed", "blocked", "pending", "running")]
            store.finish_batch(batch_id, "partial" if bad else "completed")
        else:
            store.finish_batch(batch_id, "interrupted", "进程中断；当前项保持 running，恢复时先核验")
        with write_lock:
            write_checkpoint(store, batch_id, checkpoint_path)
    return {
        "batch_id": batch_id,
        "executed": state["executed"],
        "concurrency": concurrency,
        "status": (store.get_batch(batch_id) or {}).get("status", ""),
        "counts": checkpoint_payload(store, batch_id)["counts"],
    }

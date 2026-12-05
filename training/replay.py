"""次序表回放（Step7）：脱离训练过程，用已验证的次序表完成一次真实传输。

三条硬规则：

1. **只回放已验证的次序表**。默认取 ``is_current=1 且 status=verified``；
   也可显式指定版本号或一份明确的 JSON。回放本身**从不调用 LLM**。
2. **每次都用新的测试文件、新的浏览器上下文**。上传回放捕获的新分享链接才允许交给
   下载回放；训练时的链接、页面、已下载文件都不能复用。
3. **失败不改写成功**。执行失败会把对应版本标 ``stale``（``is_current=0``，行与证据保留），
   并记录具体失败步骤；需要重训时必须显式调用，生成独立的训练记录与新版本，
   只有重新通过上传+下载哈希校验后才由 ``mark_sequence_verified`` 更新当前版本指针。

对外接口：

- ``replay_upload(service_id, file_path)``
- ``replay_download(service_id, share_url, output_dir)``
- ``run_transfer(...)``：统一实际传输入口（指定服务 / 随机候选池）
- ``retrain_service(...)``：显式重训（与回放结果分开记录）
"""

from __future__ import annotations

import json
import random
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from training.errors import (
    InputError,
    NoReplayCandidateError,
    PlanValidationError,
    SequenceNotVerifiedError,
    TrainingError,
)
from training.executor import (
    FileExpectation,
    LinkCandidate,
    execute_sequence,
    extract_share_link,
    load_test_file,
    make_test_file,
    verify_file,
    verify_share_link,
)
from training.models import OperationSequence

DEFAULT_LINK_TIMEOUT_MS = 30_000
DEFAULT_DOWNLOAD_TIMEOUT_MS = 60_000


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _screenshot(session, path: Path) -> str:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        session.page.screenshot(path=str(path), full_page=False)
        return str(path)
    except Exception:  # noqa: BLE001
        return ""


def _safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text or "site")[:60]


def _service_view(row: dict) -> dict:
    """把库里的服务记录转成执行器使用的结构。"""
    return {
        "url": row.get("entry_url") or "",
        "domain": row.get("domain") or "",
        "country": row.get("country") or "",
        "ip": row.get("ip") or "",
        "keyword": row.get("search_keyword") or "",
    }


def _failed_step(execution) -> dict:
    for log in getattr(execution, "steps", []) or []:
        if not log.ok:
            return {
                "step": log.step,
                "action": log.action,
                "control_name": log.control_name,
                "selector": log.selector,
                "frame": log.frame,
                "error_code": log.error_code,
                "error": log.error,
            }
    return {}


def _stale_reason(prefix: str, step: dict) -> str:
    if not step:
        return prefix
    return (
        f"{prefix} 第 {step.get('step')} 步({step.get('action')}) "
        f"{step.get('error_code') or 'ERROR'}: {(step.get('error') or '')[:160]}"
    )


def _training_baseline(store, service_id: str) -> dict:
    """训练阶段的对照结果（仅取训练运行，不取回放运行）。"""
    art = store.latest_training_artifact(service_id)
    if not art:
        return {}
    return {
        "artifact_id": art.get("artifact_id", ""),
        "run_id": art.get("run_id", ""),
        "share_url": art.get("share_url", ""),
        "sha256": art.get("sha256_original", ""),
        "size_bytes": int(art.get("size_bytes") or 0),
        "filename": art.get("filename", ""),
        "uploaded_at": art.get("uploaded_at", ""),
        "downloaded_sha256": art.get("download_sha256", ""),
        "downloaded_at": art.get("downloaded_at", ""),
    }


def _mark_stale(store, seq: OperationSequence, reason: str, service_id: str) -> str:
    """只有确实属于该服务、且仍是 verified 的版本才改状态，避免误伤外部 JSON。"""
    if not seq.sequence_id:
        return ""
    row = store.get_sequence(seq.sequence_id)
    if not row or row.service_id != service_id or row.seq_type != seq.seq_type:
        return ""
    if row.status != "verified":
        return row.status
    store.mark_sequence_stale(seq.sequence_id, reason)
    return "stale"


# --------------------------------------------------------------------------- #
# 加载已验证次序表
# --------------------------------------------------------------------------- #
def _refresh_verified(store, seq: OperationSequence, service_id: str, run_id: str) -> str:
    """刷新「已经是 verified」的版本时间，返回本次运行后的实际状态。

    这里**只刷新、不晋级**：上传回放只证明分享页可达，没有下载和哈希证据，
    因此绝不能把 generated/stale 的版本改写成 verified（Step2 验收：
    只有完成真实校验的流程才能标记 verified）。要晋级必须走 train_upload +
    train_download（full / 显式重训）那条带哈希校验的路径。
    """
    if not seq.sequence_id:
        return seq.status
    row = store.get_sequence(seq.sequence_id)
    if not row or row.service_id != service_id or row.seq_type != seq.seq_type:
        # 外部 JSON：不属于库里的任何版本，只回报它自己的声明状态，不写库
        return seq.status
    if row.status != "verified":
        # 库里的版本不是 verified：保持原状（既不刷新也不晋级）
        return str(row.status)
    store.mark_sequence_verified(seq.sequence_id, run_id=run_id)
    return "verified"


def load_sequence_for_replay(
    store,
    service_id: str,
    seq_type: str,
    *,
    version: int | None = None,
    json_path: str = "",
) -> tuple[OperationSequence, dict]:
    """加载回放用次序表，返回（次序表，来源说明）。

    - ``json_path``：明确指定的 JSON，按文件内容执行，来源标注 ``json``；
    - ``version``：明确版本号，必须是 ``verified``；
    - 默认：当前版本（``is_current=1``），必须是 ``verified``。
    """
    if json_path:
        path = Path(json_path).expanduser()
        if not path.is_file():
            raise InputError(f"指定的次序表 JSON 不存在: {path}", "检查 --upload-plan/--download-plan")
        try:
            seq = OperationSequence.from_json(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise InputError(f"次序表 JSON 无法解析: {path}（{type(exc).__name__}: {exc}）")
        if seq.seq_type != seq_type:
            raise InputError(
                f"JSON 是 {seq.seq_type} 次序表，不能当 {seq_type} 回放",
                "上传用 --upload-plan，下载用 --download-plan",
            )
        problems = seq.problems()
        if problems:
            raise PlanValidationError(
                f"{path.name} 未通过校验: {' / '.join(problems[:5])}",
                "回放不接受非法动作或缺少定位器的计划",
            )
        if seq.status != "verified":
            raise SequenceNotVerifiedError(
                f"{path.name} 的状态是 {seq.status}，不是 verified",
                "回放只执行已验证的次序表：先完成 full 训练并通过哈希校验，再导出该版本",
            )
        seq.service_id = service_id
        return seq, {"source": "json", "path": str(path),
                     "sequence_id": seq.sequence_id, "version": seq.version}

    if version:
        seq = store.get_sequence_by_version(service_id, seq_type, int(version))
        origin = {"source": "database", "version": int(version), "sequence_id": ""}
    else:
        seq = store.current_sequence(service_id, seq_type)
        origin = {"source": "database", "version": 0, "sequence_id": ""}

    if seq is None:
        raise SequenceNotVerifiedError(
            f"服务 {service_id} 没有可回放的 {seq_type} 次序表"
            + (f"（版本 {version}）" if version else ""),
            "先用 --mode plan/execute/full 训练并通过哈希校验；回放不接受未验证的计划",
        )
    # F10：库内加载也要过契约校验（版本、步骤、占位符），不只看 status。
    problems = seq.problems()
    if problems:
        raise PlanValidationError(
            f"{seq_type} 次序表 {seq.sequence_id} 未通过校验: {' / '.join(problems[:5])}",
            "未知 schema_version 或结构非法时不能回放；先迁移/重训该版本",
        )
    if seq.status != "verified":
        raise SequenceNotVerifiedError(
            f"{seq_type} 次序表 {seq.sequence_id} 状态是 {seq.status}，不是 verified",
            "未验证/已失效的版本不能回放；请先重训或选择正确版本",
        )
    origin.update(sequence_id=seq.sequence_id, version=seq.version)
    return seq, origin


# --------------------------------------------------------------------------- #
# 上传回放
# --------------------------------------------------------------------------- #
def replay_upload(
    service_id: str,
    file_path: str = "",
    *,
    store,
    manager,
    run_dir: str | Path,
    output_dir: str | Path | None = None,
    sequence: OperationSequence | None = None,
    origin: dict | None = None,
    version: int | None = None,
    json_path: str = "",
    allow_same_file: bool = False,
    link_timeout_ms: int = DEFAULT_LINK_TIMEOUT_MS,
    share_verify_ms: int = 45_000,
) -> dict:
    """用已验证的上传次序表上传一个**新**测试文件，返回本次新链接。

    不规划、不调用模型；页面变化导致定位失败时，失败步骤会被记录，
    对应版本标 ``stale``，历史版本与证据保留。
    """
    started = time.time()
    row = store.get_service(service_id)
    if not row:
        raise InputError(f"服务不存在: {service_id}", "先用 --mode plan/execute 训练该站点")
    service = _service_view(row)
    entry = service["url"]
    domain = service["domain"] or urlsplit(entry).netloc
    run_dir = Path(run_dir)
    evidence_dir = run_dir / "evidence" / _safe_name(domain) / "replay-upload"
    evidence_dir.mkdir(parents=True, exist_ok=True)

    if sequence is None:
        sequence, origin = load_sequence_for_replay(
            store, service_id, "upload", version=version, json_path=json_path
        )
    origin = origin or {"source": "database", "sequence_id": sequence.sequence_id,
                        "version": sequence.version}
    baseline = _training_baseline(store, service_id)

    result: dict = {
        "action": "replay_upload",
        "service_id": service_id,
        "domain": domain,
        "entry_url": entry,
        "status": "unknown",
        "error_code": "",
        "error": "",
        "run_id": "",
        "test_file": {},
        "sequence": {
            "sequence_id": sequence.sequence_id,
            "version": sequence.version,
            "origin": origin.get("source", ""),
            "status_before": "verified",
            "status_after": "",
        },
        "training": baseline,
        "share_url": "",
        "share_verified": False,
        "artifact_id": "",
        "failed_step": {},
        "execution": {},
        "evidence_dir": str(evidence_dir),
        "elapsed": 0.0,
    }

    # ---- 新测试文件：与训练基线字节相同则拒绝（不能拿旧文件冒充新回放）----
    try:
        tf = load_test_file(file_path) if file_path else make_test_file(
            Path(output_dir or run_dir) / "test_files" / "replay"
        )
    except TrainingError as exc:
        result.update(status="failed", error_code=getattr(exc, "code", "TEST_FILE_ERROR"),
                      error=exc.message)
        return result
    result["test_file"] = tf.to_dict()

    if baseline.get("sha256") and tf.sha256 == baseline["sha256"] and not allow_same_file:
        result.update(
            status="failed",
            error_code="REPLAY_SAME_FILE",
            error="回放测试文件与训练文件字节完全相同，无法证明是新的实际传输",
        )
        return result

    run_id = store.create_run(
        service_id=service_id,
        mode="replay_upload",
        seq_type="upload",
        sequence_id=sequence.sequence_id,
        sequence_version=sequence.version,
        evidence_dir=str(evidence_dir),
        phase="prepare",
    )
    result["run_id"] = run_id
    store.bind_run_sequence(run_id, sequence.sequence_id, sequence.version)

    session = manager.open(entry)
    execution = None
    try:
        if session.error:
            store.finish_run(run_id, "failed", error_code="NETWORK_ERROR",
                             error_message=session.error, phase="navigate")
            result.update(status="page_error", error_code="NETWORK_ERROR", error=session.error)
            return result

        snapshot = session.observe(settle=True)
        if snapshot.error:
            store.finish_run(run_id, "failed", error_code="NETWORK_ERROR",
                             error_message=snapshot.error, phase="navigate")
            result.update(status="page_error", error_code="NETWORK_ERROR", error=snapshot.error)
            return result
        _screenshot(session, evidence_dir / "01-upload-page.png")

        variables = {
            "ENTRY_URL": entry,
            "TEST_FILE": tf.path,
            "ORIGINAL_SHA256": tf.sha256,
            "DOWNLOAD_DIR": str(run_dir / "downloads" / _safe_name(domain)),
            "RUN_ID": run_id,
            "SERVICE_ID": service_id,
            "ARTIFACT_ID": "",
        }
        Path(variables["DOWNLOAD_DIR"]).mkdir(parents=True, exist_ok=True)

        execution = execute_sequence(
            sequence, variables, session,
            entry_url=entry, test_file=tf,
            evidence_dir=evidence_dir, run_id=run_id,
            link_timeout_ms=link_timeout_ms,
        )
        result["execution"] = execution.to_dict()
        _screenshot(session, evidence_dir / "02-after-upload.png")

        # ---- 执行失败：记录失败步骤，标 stale，不提取链接 ----
        if not execution.ok:
            failed = _failed_step(execution)
            result["failed_step"] = failed
            reason = _stale_reason("上传回放失败", failed)
            after = _mark_stale(store, sequence, reason, service_id)
            result["sequence"]["status_after"] = after or "stale"
            store.finish_run(run_id, "failed",
                             error_code=execution.error_code or "REPLAY_FAILED",
                             error_message=reason, phase="execute")
            result.update(status="stale", error_code=execution.error_code or "REPLAY_FAILED",
                          error=reason)
            _write_replay_evidence(evidence_dir, result)
            _record_replay_observation(store, result, "upload")
            return result

        # ---- 提取本次新链接 ----
        link = None
        rejected: list[dict] = []
        if variables.get("SHARE_URL"):
            # 次序表自己带了 extract_link：直接用这次执行写进变量的新链接
            link = LinkCandidate(
                url=variables["SHARE_URL"], source="sequence", raw="", score=100
            )
        else:
            link, rejected = extract_share_link(
                session, entry_url=entry, token=tf.token, filename=tf.filename,
                timeout_ms=link_timeout_ms,
            )
            if link:
                variables["SHARE_URL"] = link.url

        if link is None:
            failed = {"stage": "extract_link", "error_code": "LINK_NOT_FOUND",
                      "error": f"排除 {len(rejected)} 条候选后仍无合格分享链接"}
            result["failed_step"] = failed
            reason = "上传回放完成后未提取到分享链接"
            after = _mark_stale(store, sequence, reason, service_id)
            result["sequence"]["status_after"] = after or "stale"
            store.finish_run(run_id, "failed", error_code="LINK_NOT_FOUND",
                             error_message=reason, phase="extract_link")
            result.update(status="stale", error_code="LINK_NOT_FOUND", error=reason)
            _write_replay_evidence(evidence_dir, result)
            _record_replay_observation(store, result, "upload")
            return result

        result["share_url"] = link.url
        result["share_link_found"] = True

        # ---- 新链接不能与训练链接相同 ----
        old_share = str(baseline.get("share_url") or "").rstrip("/")
        new_share = str(link.url or "").rstrip("/")
        if old_share and new_share and old_share == new_share:
            store.finish_run(run_id, "failed", error_code="REPLAY_REUSED_LINK",
                             error_message="回放得到与训练相同的分享链接", phase="extract_link")
            result.update(
                status="failed",
                error_code="REPLAY_REUSED_LINK",
                error="本次回放得到与训练时相同的分享链接，不能证明是新文件的新传输",
            )
            _write_replay_evidence(evidence_dir, result)
            return result

        # ---- 新上下文复核分享页 ----
        verification = verify_share_link(
            manager, link.url, test_file=tf, entry_url=entry,
            evidence_dir=evidence_dir, timeout_ms=share_verify_ms,
        )
        result["share_verification"] = verification
        result["share_verified"] = bool(
            verification.get("reachable")
            and verification.get("anonymous")
            and (verification.get("token_found")
                 or verification.get("filename_found")
                 or verification.get("download_entry"))
        )

        policy = verification.get("policy", "unknown")
        artifact_id = store.save_artifact(
            run_id=run_id,
            service_id=service_id,
            filename=tf.filename,
            size_bytes=tf.size_bytes,
            sha256_original=tf.sha256,
            share_url=link.url,
            file_url=verification.get("download_entry", ""),
            storage_policy=policy,
            note=f"回放上传（{origin.get('source', '')} v{sequence.version}）",
        )
        result["artifact_id"] = artifact_id
        variables["ARTIFACT_ID"] = artifact_id

        if not result["share_verified"]:
            reason = (
                f"新上下文复核未通过：HTTP {verification.get('status')}，"
                f"含文件名={verification.get('filename_found')}，"
                f"下载入口={bool(verification.get('download_entry'))}"
            )
            store.finish_run(run_id, "failed", error_code="SHARE_LINK_NOT_VERIFIED",
                             error_message=reason, phase="verify")
            result.update(status="failed", error_code="SHARE_LINK_NOT_VERIFIED", error=reason)
            _write_replay_evidence(evidence_dir, result)
            _record_replay_observation(store, result, "upload")
            return result

        # ---- 成功：只刷新已是 verified 的版本，不晋级 ----
        result["sequence"]["status_after"] = _refresh_verified(
            store, sequence, service_id, run_id
        )
        store.finish_run(run_id, "succeeded", phase="verify")
        result.update(status="succeeded")
        _write_replay_evidence(evidence_dir, result)
        _record_replay_observation(store, result, "upload")
        return result
    except TrainingError as exc:
        store.finish_run(run_id, "failed", error_code=getattr(exc, "code", "EXECUTION_ERROR"),
                         error_message=exc.message, phase="execute")
        result.update(status="failed", error_code=getattr(exc, "code", "EXECUTION_ERROR"),
                      error=exc.message)
        return result
    except Exception as exc:  # noqa: BLE001
        store.finish_run(run_id, "failed", error_code="UNEXPECTED_ERROR",
                         error_message=f"{type(exc).__name__}: {exc}", phase="execute")
        result.update(status="failed", error_code="UNEXPECTED_ERROR",
                      error=f"{type(exc).__name__}: {exc}")
        return result
    finally:
        session.close()
        result["elapsed"] = round(time.time() - started, 2)
        try:
            _write_replay_evidence(evidence_dir, result)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 下载回放
# --------------------------------------------------------------------------- #
def replay_download(
    service_id: str,
    share_url: str = "",
    output_dir: str | Path | None = None,
    *,
    store,
    manager,
    run_dir: str | Path,
    sequence: OperationSequence | None = None,
    origin: dict | None = None,
    version: int | None = None,
    json_path: str = "",
    artifact_id: str = "",
    expected_sha256: str = "",
    expected_size: int = 0,
    timeout_ms: int = DEFAULT_DOWNLOAD_TIMEOUT_MS,
) -> dict:
    """用已验证的下载次序表从**本次回放的新链接**下载并做哈希校验。"""
    started = time.time()
    row = store.get_service(service_id)
    if not row:
        raise InputError(f"服务不存在: {service_id}", "先训练该站点再回放")
    service = _service_view(row)
    domain = service["domain"] or urlsplit(share_url).netloc
    run_dir = Path(run_dir)
    evidence_dir = run_dir / "evidence" / _safe_name(domain) / "replay-download"
    evidence_dir.mkdir(parents=True, exist_ok=True)

    if sequence is None:
        sequence, origin = load_sequence_for_replay(
            store, service_id, "download", version=version, json_path=json_path
        )
    origin = origin or {"source": "database", "sequence_id": sequence.sequence_id,
                        "version": sequence.version}

    art = {}
    if artifact_id:
        art = store.get_artifact(artifact_id) or {}
    if not art:
        art = store.latest_replay_artifact(service_id) or store.latest_training_artifact(service_id) or {}
    share = share_url or str(art.get("share_url") or "")
    sha = expected_sha256 or str(art.get("sha256_original") or "")
    size = int(expected_size or art.get("size_bytes") or 0)
    baseline = _training_baseline(store, service_id)

    result: dict = {
        "action": "replay_download",
        "service_id": service_id,
        "domain": domain,
        "status": "unknown",
        "error_code": "",
        "error": "",
        "run_id": "",
        "share_url": share,
        "artifact_id": artifact_id or str(art.get("artifact_id") or ""),
        "expected": {"sha256": sha, "size_bytes": size},
        "training": baseline,
        "downloaded_path": "",
        "download_sha256": "",
        "download_size": 0,
        "verification": {},
        "sequence": {
            "sequence_id": sequence.sequence_id,
            "version": sequence.version,
            "origin": origin.get("source", ""),
            "status_before": "verified",
            "status_after": "",
        },
        "failed_step": {},
        "execution": {},
        "evidence_dir": str(evidence_dir),
        "elapsed": 0.0,
    }

    if not share:
        result.update(status="failed", error_code="MISSING_ARTIFACT",
                      error="没有可下载的分享链接（应先完成上传回放）")
        return result
    if not sha:
        result.update(status="failed", error_code="MISSING_ARTIFACT",
                      error="缺少本次回放文件的 SHA-256，无法判断下载是否正确")
        return result

    run_id = store.create_run(
        service_id=service_id,
        mode="replay_download",
        seq_type="download",
        sequence_id=sequence.sequence_id,
        sequence_version=sequence.version,
        evidence_dir=str(evidence_dir),
        phase="prepare",
    )
    result["run_id"] = run_id
    store.bind_run_sequence(run_id, sequence.sequence_id, sequence.version)

    session = manager.open(share, timeout_ms=timeout_ms)
    variables: dict = {}
    execution = None
    try:
        status = int(session.last_status or 0)
        result["share_page_status"] = status
        if session.error and not status:
            store.finish_run(run_id, "failed", error_code="NETWORK_ERROR",
                             error_message=session.error, phase="navigate")
            result.update(status="page_error", error_code="NETWORK_ERROR", error=session.error)
            return result
        if status in (404, 410):
            # 链接被消耗/过期属于链接问题，不下结论说次序表失效
            store.finish_run(run_id, "failed", error_code="LINK_CONSUMED",
                             error_message=f"分享页返回 HTTP {status}", phase="navigate")
            result.update(status="link_consumed", error_code="LINK_CONSUMED",
                          error=f"分享页返回 HTTP {status}：链接已消耗或过期，需重新上传")
            return result
        if status >= 400:
            store.finish_run(run_id, "failed", error_code="SHARE_LINK_UNREACHABLE",
                             error_message=f"分享页返回 HTTP {status}", phase="navigate")
            result.update(status="failed", error_code="SHARE_LINK_UNREACHABLE",
                          error=f"分享页返回 HTTP {status}")
            return result

        snapshot = session.observe(settle=True)
        if snapshot.error:
            store.finish_run(run_id, "failed", error_code="NETWORK_ERROR",
                             error_message=snapshot.error, phase="navigate")
            result.update(status="page_error", error_code="NETWORK_ERROR", error=snapshot.error)
            return result
        _screenshot(session, evidence_dir / "01-share-page.png")

        download_dir = run_dir / "downloads" / _safe_name(domain) / "replay"
        download_dir.mkdir(parents=True, exist_ok=True)
        variables = {
            "SHARE_URL": share,
            "ENTRY_URL": service["url"],
            "DOWNLOAD_DIR": str(download_dir),
            "ORIGINAL_SHA256": sha,
            "RUN_ID": run_id,
            "SERVICE_ID": service_id,
            "ARTIFACT_ID": result["artifact_id"],
        }

        execution = execute_sequence(
            sequence, variables, session,
            entry_url=share, evidence_dir=evidence_dir, run_id=run_id,
        )
        result["execution"] = execution.to_dict()
        _screenshot(session, evidence_dir / "02-after-download.png")
        result["final_url"] = session.page.url if not session.page.is_closed() else ""

        if not execution.ok:
            failed = _failed_step(execution)
            result["failed_step"] = failed
            reason = _stale_reason("下载回放失败", failed)
            after = _mark_stale(store, sequence, reason, service_id)
            result["sequence"]["status_after"] = after or "stale"
            store.finish_run(run_id, "failed",
                             error_code=execution.error_code or "REPLAY_FAILED",
                             error_message=reason, phase="execute")
            result.update(status="stale", error_code=execution.error_code or "REPLAY_FAILED",
                          error=reason)
            _write_replay_evidence(evidence_dir, result)
            _record_replay_observation(store, result, "download")
            return result

        downloaded = str(variables.get("DOWNLOADED_FILE") or "")
        result["downloaded_path"] = downloaded
        check = verify_file(
            FileExpectation(sha256=sha, size_bytes=size,
                            filename=str(art.get("filename") or ""),
                            artifact_id=result["artifact_id"], share_url=share),
            downloaded,
        ) if downloaded else {
            "ok": False, "reasons": ["下载动作没有产生落盘文件"], "is_html": False,
            "sha256": "", "size_bytes": 0, "path": "", "exists": False,
        }
        result["verification"] = check
        result["download_sha256"] = check.get("sha256", "")
        result["download_size"] = check.get("size_bytes", 0)

        if not check["ok"]:
            # 拿到错文件同样说明这张下载次序表不再有效，定位到 verify 步骤
            verify_step = next(
                (s for s in reversed(sequence.steps) if s.action == "verify"), None
            )
            failed = {
                "step": verify_step.step if verify_step else len(sequence.steps),
                "action": "verify",
                "error_code": "HASH_MISMATCH" if any(
                    "SHA-256" in r for r in check.get("reasons") or []
                ) else "INVALID_FILE",
                "error": "；".join(check.get("reasons") or []),
            }
            result["failed_step"] = failed
            reason = _stale_reason("下载回放校验失败", failed)
            after = _mark_stale(store, sequence, reason, service_id)
            result["sequence"]["status_after"] = after or "stale"
            store.finish_run(run_id, "failed", error_code=failed["error_code"],
                             error_message=reason, phase="verify")
            result.update(status="stale", error_code=failed["error_code"], error=reason)
            _write_replay_evidence(evidence_dir, result)
            _record_replay_observation(store, result, "download")
            return result

        # ---- 通过：写回下载结果；只刷新已是 verified 的版本，不晋级 ----
        if result["artifact_id"]:
            store.record_download(result["artifact_id"], downloaded, check["sha256"])
        status_after = _refresh_verified(store, sequence, service_id, run_id)
        upload_seq = store.current_sequence(service_id, "upload")
        if upload_seq and upload_seq.sequence_id and upload_seq.status == "verified":
            store.mark_sequence_verified(upload_seq.sequence_id, run_id=run_id)
        result["sequence"]["status_after"] = status_after
        store.finish_run(run_id, "succeeded", phase="verify")
        result.update(status="succeeded")
        _write_replay_evidence(evidence_dir, result)
        _record_replay_observation(store, result, "download")
        return result
    except TrainingError as exc:
        store.finish_run(run_id, "failed", error_code=getattr(exc, "code", "EXECUTION_ERROR"),
                         error_message=exc.message, phase="execute")
        result.update(status="failed", error_code=getattr(exc, "code", "EXECUTION_ERROR"),
                      error=exc.message)
        return result
    except Exception as exc:  # noqa: BLE001
        store.finish_run(run_id, "failed", error_code="UNEXPECTED_ERROR",
                         error_message=f"{type(exc).__name__}: {exc}", phase="execute")
        result.update(status="failed", error_code="UNEXPECTED_ERROR",
                      error=f"{type(exc).__name__}: {exc}")
        return result
    finally:
        session.close()
        result["elapsed"] = round(time.time() - started, 2)
        try:
            _write_replay_evidence(evidence_dir, result)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 证据与观测（训练结果 / 回放结果分开记录）
# --------------------------------------------------------------------------- #
def _write_replay_evidence(evidence_dir: Path, result: dict) -> None:
    payload = dict(result)
    payload.pop("execution", None)  # 执行日志已单独写 execution.json
    _write_json(evidence_dir / "replay-result.json", payload)


def _record_replay_observation(store, result: dict, stage: str) -> None:
    training = result.get("training") or {}
    replay = {
        "run_id": result.get("run_id", ""),
        "share_url": result.get("share_url", ""),
        "artifact_id": result.get("artifact_id", ""),
        "sha256": (result.get("test_file") or {}).get("sha256")
                  or result.get("download_sha256", ""),
        "size_bytes": (result.get("test_file") or {}).get("size_bytes")
                      or result.get("download_size", 0),
        "downloaded_path": result.get("downloaded_path", ""),
        "status": result.get("status", ""),
    }
    comparison = {
        "same_file": bool(training.get("sha256") and replay["sha256"]
                          and training["sha256"] == replay["sha256"]),
        "same_share_url": bool(
            str(training.get("share_url") or "").rstrip("/")
            and str(training.get("share_url") or "").rstrip("/")
            == str(replay.get("share_url") or "").rstrip("/")
        ),
        "size_delta": int(replay.get("size_bytes") or 0) - int(training.get("size_bytes") or 0),
    }
    store.add_observation(
        "replay_result",
        {
            "stage": stage,
            "training": training,
            "replay": replay,
            "comparison": comparison,
            "sequence": result.get("sequence", {}),
            "failed_step": result.get("failed_step", {}),
            "verification": result.get("verification", {}),
        },
        service_id=result.get("service_id", ""),
        artifact_id=result.get("artifact_id", ""),
        evidence_path=str(Path(result.get("evidence_dir", "")) / "replay-result.json"),
        method="replay",
        note=(
            "回放结果与训练结果分列；不一致或失败不修改训练记录，只按失败步骤标 stale"
        ),
    )


# --------------------------------------------------------------------------- #
# 统一实际传输入口
# --------------------------------------------------------------------------- #
def _candidate_summary(row: dict) -> dict:
    return {
        "service_id": row.get("service_id", ""),
        "domain": row.get("domain", ""),
        "entry_url": row.get("entry_url", ""),
        "size_bytes": int(row.get("size_bytes") or 0),
        "storage_policy": row.get("storage_policy", ""),
        "last_replay_at": row.get("last_replay_at", ""),
        "last_replay_download_at": row.get("last_replay_download_at", ""),
        "artifact_id": row.get("artifact_id", ""),
    }


def select_transfer_service(
    store,
    *,
    service_id: str = "",
    random_mode: bool = False,
    since_days: float = 7.0,
    min_size: int = 0,
    max_size: int = 0,
    storage_policy: str = "anonymous_hosted",
    seed: int | None = None,
    limit: int = 30,
) -> dict:
    """决定这次实际传输用哪个服务，并记录候选池与最终 ID。

    - 指定 ``service_id``：只用它，候选池就是它自己；
    - ``random_mode``：只从 ``store.replay_candidates()``（近期回放真正通过）里挑，
      不会退回输入清单中的所有站点。
    """
    filters = {
        "since_days": since_days,
        "min_size": int(min_size or 0),
        "max_size": int(max_size or 0),
        "storage_policy": storage_policy,
        "limit": int(limit),
    }
    if service_id:
        row = store.get_service(service_id)
        if not row:
            raise InputError(f"服务不存在: {service_id}", "检查 --service-id/--url")
        return {
            "mode": "explicit",
            "seed": seed,
            "filters": filters,
            "candidate_pool": [_candidate_summary(row)],
            "candidate_count": 1,
            "skipped": [],
            "service_id": service_id,
            "domain": row.get("domain", ""),
        }

    if not random_mode:
        raise InputError(
            "实际传输需要 --service-id/--url，或显式选择 --random",
            "随机模式只从近期回放通过的服务里挑，不会从整张清单随机",
        )

    rows = store.replay_candidates(
        since_days=since_days,
        min_size=min_size,
        max_size=max_size,
        storage_policy=storage_policy,
        limit=limit,
    )
    pool = [_candidate_summary(r) for r in rows]
    if not pool:
        raise NoReplayCandidateError(
            "没有满足条件的候选服务（近期回放通过 + 当前双次序表已验证 + 文件大小/访问方式匹配）",
            "先对目标站点完成 --mode full 训练并通过哈希校验，再积累回放记录；"
            "或放宽 --since-days/--min-size/--max-size/--storage-policy",
        )

    rng = random.Random(seed)
    order = list(range(len(pool)))
    rng.shuffle(order)
    skipped: list[dict] = []
    for index in order:
        candidate = pool[index]
        sid = candidate["service_id"]
        ok = True
        for seq_type in ("upload", "download"):
            seq = store.current_sequence(sid, seq_type)
            if not seq or seq.status != "verified":
                skipped.append({**candidate, "reason": f"{seq_type} 次序表不是已验证的当前版本"})
                ok = False
                break
        if ok:
            return {
                "mode": "random",
                "seed": seed,
                "filters": filters,
                "candidate_pool": pool,
                "candidate_count": len(pool),
                "skipped": skipped,
                "service_id": sid,
                "domain": candidate["domain"],
            }

    raise NoReplayCandidateError(
        "候选池里的服务都缺少当前已验证的上传/下载次序表",
        "重新训练并完整跑通一次上传+下载校验，再重试随机传输",
    )


def run_transfer(
    *,
    store,
    manager,
    run_dir: str | Path,
    output_dir: str | Path | None = None,
    service_id: str = "",
    random_mode: bool = False,
    file_path: str = "",
    since_days: float = 7.0,
    min_size: int = 0,
    max_size: int = 0,
    storage_policy: str = "anonymous_hosted",
    seed: int | None = None,
    link_timeout_ms: int = DEFAULT_LINK_TIMEOUT_MS,
    download_timeout_ms: int = DEFAULT_DOWNLOAD_TIMEOUT_MS,
    retrain_on_failure: bool = False,
    allow_same_file: bool = False,
    upload_json: str = "",
    download_json: str = "",
    upload_version: int | None = None,
    download_version: int | None = None,
) -> dict:
    """统一实际传输：选服务 → 加载双次序表 → 回放上传 → 回放下载 → 哈希校验。

    上传与下载次序表都在**动手之前**加载并检查，缺一张就不会开始上传。
    回放失败时不会自动改表；``retrain_on_failure=True`` 才会显式重训，
    且重训结果单独记录，不会把原回放标成成功。
    """
    started = time.time()
    selection = select_transfer_service(
        store, service_id=service_id, random_mode=random_mode,
        since_days=since_days, min_size=min_size, max_size=max_size,
        storage_policy=storage_policy, seed=seed,
    )
    sid = selection["service_id"]

    # 先加载两张表，任何一张不可回放就不开始上传
    up_seq, up_origin = load_sequence_for_replay(
        store, sid, "upload", version=upload_version, json_path=upload_json
    )
    down_seq, down_origin = load_sequence_for_replay(
        store, sid, "download", version=download_version, json_path=download_json
    )
    selection["sequences"] = {
        "upload": {"sequence_id": up_seq.sequence_id, "version": up_seq.version,
                   "source": up_origin.get("source")},
        "download": {"sequence_id": down_seq.sequence_id, "version": down_seq.version,
                     "source": down_origin.get("source")},
    }

    result: dict = {
        "action": "transfer",
        "service_id": sid,
        "domain": selection.get("domain", ""),
        "status": "unknown",
        "selection": selection,
        "upload": {},
        "download": {},
        "retrain": {},
        "elapsed": 0.0,
    }

    upload = replay_upload(
        sid, file_path,
        store=store, manager=manager, run_dir=run_dir, output_dir=output_dir,
        sequence=up_seq, origin=up_origin, allow_same_file=allow_same_file,
        link_timeout_ms=link_timeout_ms,
    )
    result["upload"] = upload
    if upload.get("status") != "succeeded":
        result["status"] = "failed"
        result["error_code"] = upload.get("error_code", "")
        result["error"] = upload.get("error", "")
        if retrain_on_failure:
            result["retrain"] = retrain_service(
                _service_view(store.get_service(sid) or {}),
                store=store, manager=manager, run_dir=run_dir, output_dir=output_dir,
                link_timeout_ms=link_timeout_ms, download_timeout_ms=download_timeout_ms,
            )
        result["elapsed"] = round(time.time() - started, 2)
        return result

    download = replay_download(
        sid, upload.get("share_url", ""),
        output_dir,
        store=store, manager=manager, run_dir=run_dir, sequence=down_seq, origin=down_origin,
        artifact_id=upload.get("artifact_id", ""),
        expected_sha256=(upload.get("test_file") or {}).get("sha256", ""),
        expected_size=int((upload.get("test_file") or {}).get("size_bytes") or 0),
        timeout_ms=download_timeout_ms,
    )
    result["download"] = download

    if download.get("status") != "succeeded":
        result["status"] = "failed"
        result["error_code"] = download.get("error_code", "")
        result["error"] = download.get("error", "")
        if retrain_on_failure:
            result["retrain"] = retrain_service(
                _service_view(store.get_service(sid) or {}),
                store=store, manager=manager, run_dir=run_dir, output_dir=output_dir,
                link_timeout_ms=link_timeout_ms, download_timeout_ms=download_timeout_ms,
            )
        result["elapsed"] = round(time.time() - started, 2)
        return result

    result["status"] = "succeeded"
    result["elapsed"] = round(time.time() - started, 2)
    return result


# --------------------------------------------------------------------------- #
# 显式重训（独立记录 + 通过后才更新当前版本指针）
# --------------------------------------------------------------------------- #
def retrain_service(
    service: dict,
    *,
    store,
    manager,
    run_dir: str | Path,
    output_dir: str | Path | None = None,
    test_file: str = "",
    link_timeout_ms: int = DEFAULT_LINK_TIMEOUT_MS,
    download_timeout_ms: int = DEFAULT_DOWNLOAD_TIMEOUT_MS,
) -> dict:
    """显式重训：重新规划（可能用模型）→ 上传 → 下载校验。

    - 运行记录用 ``retrain_upload`` / ``retrain_download``，与回放分开；
    - 新版本在哈希校验通过前不会成为当前版本；
    - 返回 ``promoted`` 明确说明当前版本指针是否被更新。
    """
    from training.executor import train_download, train_upload

    started = time.time()
    upload = train_upload(
        service, test_file=test_file,
        manager=manager, store=store, sequence=None,
        run_dir=run_dir, output_dir=output_dir,
        link_timeout_ms=link_timeout_ms,
        run_mode="retrain_upload",
    )
    result: dict = {"status": "failed", "stage": "upload", "promoted": False,
                    "upload": upload, "download": {}, "elapsed": 0.0}
    if upload.get("status") != "succeeded" or not upload.get("artifact_id"):
        result["elapsed"] = round(time.time() - started, 2)
        return result

    artifact = store.get_artifact(upload["artifact_id"])
    download = train_download(
        service, artifact,
        manager=manager, store=store, run_dir=run_dir, output_dir=output_dir,
        timeout_ms=download_timeout_ms, run_mode="retrain_download",
    )
    result["download"] = download
    if download.get("status") == "succeeded":
        result["status"] = "succeeded"
        result["stage"] = "download"
        result["promoted"] = True  # train_download 已 mark_sequence_verified 上传端
    result["elapsed"] = round(time.time() - started, 2)
    return result

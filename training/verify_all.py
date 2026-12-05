"""自动化回归测试：按已收集的网址与次序表逐条执行并验收。

用途：Step8 第二阶段交付之后，用一个**独立于训练流程**的程序回答一个问题——
``training/`` 收集到的操作序列，今天还能不能按原样把文件传上去、下回来。

输入（两者都不改动）：

1. 网址数据：``网址筛查_可用清单结果.xlsx``（域名 / URL / IP / 国家）；
2. 操作序列：数据库 ``services`` / ``sequences`` / ``artifacts``（默认
   ``training/output/training.db``，可 ``--db`` 指向其它批次的库）。

每个 URL 视为一个测试用例，检查项固定为：

``url_in_input → sequence_upload_verified → sequence_download_verified →
replay_upload_succeeded → share_link_verified → replay_download_succeeded →
hash_match → db_runs_recorded``

只有全部必需检查通过，用例才算通过。统计口径：

- **总体成功率 = 通过用例数 ÷ 已执行用例数**（分母写清楚，不混入跳过项）；
- **覆盖率 = 已执行 ÷ 清单内用例数**（哪些站点根本没有已验证次序表，单独报）；
- **分网址成功率 = 该网址通过的检查项 ÷ 检查项总数**。

可复现性：

- 用例顺序固定为（来源行号, URL）；
- 测试文件内容由 ``seed + 用例键 + 重复序号`` 决定，不含时间戳，重跑哈希相同；
- 报告里记录输入文件/数据库指纹、命令、种子、每个用例的文件哈希与 run_id；
- ``--repeat N`` 可把同一用例重复 N 次，全部计入分母，用于观察偶发失败。

运行（项目根目录）::

    # 1) 只用本地数据做静态检查（不联网，验证次序表结构）
    python -m training.verify_all --offline --db training/output/_acceptance/live_full/training.db

    # 2) 真实执行：逐条回放上传+下载并校验哈希
    python -m training.verify_all --db training/output/_acceptance/live_full/training.db \
        --output-dir training/output/verify_runs

退出码：0 = passed，或有通过且仅含业务允许的跳过（状态 incomplete）；
8 = 未充分测试（没有执行/没有通过/存在阻塞）；7 = 有失败用例；3 = 输入不可用。
离线模式只做静态预检、不执行回放，因此不会返回 0。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

if __package__ in (None, ""):  # pragma: no cover - 仅直接执行脚本时触发
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from training.browser import SessionManager
from training.config import CONFIG, set_output_dir
from training.errors import InputError, TrainingError
from training.loader import load_services
from training.replay import replay_download, replay_upload

EXIT_FAILED = 7
#: 没有执行到任何用例、没有通过用例，或存在被阻塞的站点：属于「未充分测试」，
#: 不能当成验收成功（F07）。跳过项在业务允许时仍可返回 0，但报告状态为 incomplete。
EXIT_INCOMPLETE = 8

#: 必需检查项（顺序即报告顺序）；每个用例固定 8 项，便于横向比较
CHECKS = (
    ("service_in_db", "清单 URL 在操作序列库中有对应服务"),
    ("sequence_upload_verified", "上传次序表存在且为 verified"),
    ("sequence_download_verified", "下载次序表存在且为 verified"),
    ("replay_upload_succeeded", "按上传次序表回放成功"),
    ("share_link_verified", "新分享链接在无 Cookie 上下文可达"),
    ("replay_download_succeeded", "按下载次序表回放成功"),
    ("hash_match", "下载文件字节数与 SHA-256 与原文件一致"),
    ("db_runs_recorded", "runs 表记录成功且证据目录存在"),
)

#: 测试文件默认字节数（与训练时一致，便于对比）
DEFAULT_FILE_SIZE = 2048


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _norm_url(url: str) -> str:
    """规范化 URL 用于**关联**，保留路径与查询的大小写（F04）。

    只归一化不影响服务身份的差异：scheme/hostname 小写、去掉默认端口、
    去掉片段、把空路径视作 ``/``、去掉非根路径的尾部斜杠。
    路径与查询参数必须原样保留：``/Upload?k=A`` 和 ``/upload?k=a`` 是两个入口，
    按域名回退会把 A 的验收写成 B 的结果，所以宁可不匹配也不猜。
    """
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        # 域名/别名写法（如 --only hostize.com）：host 本身不区分大小写
        return text.rstrip("/").lower()
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return text
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        return text
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if (port is None or default_port) else f"{host}:{port}"
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def _match_service(
    url: str,
    by_url: dict,
    by_domain: dict,
    *,
    allow_domain_alias: bool = False,
) -> dict | None:
    """按**完整规范化入口**精确关联服务（F04）。

    默认不做同域回退：同一域名下的不同路径/查询是不同服务入口，按域名兜底会把
    针对 A 的验收记到 B 头上。只有调用方显式 ``allow_domain_alias=True``（明确的
    别名映射场景）时才使用域名索引。
    """
    hit = by_url.get(_norm_url(url))
    if hit:
        return hit
    if not allow_domain_alias:
        return None
    domain = (urlsplit(url).hostname or "").lower()
    if domain.startswith("www."):
        domain = domain[4:]
    for key, row in by_domain.items():
        if key == domain or key == f"www.{domain}":
            return row
    return None


def _safe_name(text: str) -> str:
    keep = [c if (c.isalnum() or c in "-._") else "_" for c in str(text)]
    return "".join(keep)[:80] or "case"


def make_probe_file(
    directory: str | Path, *, seed: int, case_key: str, repeat: int = 0,
    size: int = DEFAULT_FILE_SIZE,
) -> dict:
    """生成确定性测试文件：同一 (seed, case_key, repeat) 每次字节完全相同。

    不使用时间戳/随机数，因此重跑同一组用例会得到相同 SHA-256，可作为
    「结果可复现」的直接证据；内容仍是可读说明 + 填充。
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    token = _sha256_text(f"{seed}:{case_key}:{repeat}")[:12]
    filename = f"verifyprobe-{token}.txt"
    path = directory / filename
    header = (
        "AUTOMATED VERIFICATION PROBE - NOT REAL DATA\n"
        f"case: {case_key}\nrepeat: {repeat}\nseed: {seed}\n"
        "purpose: replay a stored upload/download sequence and compare hashes\n"
        "---\n"
    ).encode("utf-8")
    filler_unit = _sha256_text(f"{seed}:{case_key}:{repeat}:filler").encode("ascii")
    target = max(512, int(size))
    body = (filler_unit * ((target // len(filler_unit)) + 1))[: max(0, target - len(header))]
    path.write_bytes(header + body)
    return {
        "path": str(path),
        "filename": path.name,
        "size_bytes": path.stat().st_size,
        "sha256": _sha256_file(path),
        "token": token,
    }


def _check(
    name: str,
    ok: bool,
    reason: str = "",
    detail: dict | None = None,
    *,
    executed: bool = True,
) -> dict:
    return {
        "name": name,
        "ok": bool(ok),
        "reason": "" if ok else (reason or "未通过"),
        "detail": detail or {},
        # 未执行的检查不计入分母，也不算失败（F06）；由 visible_checks 统一过滤
        "executed": bool(executed),
    }


def visible_checks(case: dict) -> list[dict]:
    """本用例真正执行过的检查项；CSV、JSON、Markdown 与汇总共用同一口径。"""
    return [c for c in (case.get("checks") or []) if c.get("executed", True)]


# --------------------------------------------------------------------------- #
# 用例准备
# --------------------------------------------------------------------------- #
def _service_index(store) -> tuple[dict[str, dict], dict[str, dict]]:
    """返回 (URL 索引, 域名索引)；两者都用规范化后的键。"""
    by_url: dict[str, dict] = {}
    by_domain: dict[str, dict] = {}
    for row in store.list_services():
        by_url.setdefault(_norm_url(row["entry_url"]), row)
        domain = str(row.get("domain") or "").strip().lower()
        if domain:
            by_domain.setdefault(domain, row)
    return by_url, by_domain


def build_cases(loaded, store, *, targets: list[str], limit: int | None) -> list[dict]:
    """把「清单 URL」与「库里服务」对齐，生成固定顺序的用例列表。"""
    by_url, by_domain = _service_index(store)
    cases: list[dict] = []
    for service in loaded.services:
        url = service["url"]
        row = _match_service(url, by_url, by_domain)
        cases.append(
            {
                "key": f"row{service.get('source_row') or 0}:{_norm_url(url)}",
                "url": url,
                "domain": service.get("domain") or "",
                "source_row": service.get("source_row") or 0,
                "country": service.get("country") or "",
                "service_id": (row or {}).get("service_id", ""),
                "service_row": row or {},
            }
        )
    cases.sort(key=lambda c: (c["source_row"], c["url"]))

    if targets:
        wanted = {_norm_url(t) for t in targets}
        picked = []
        used: set[str] = set()
        for case in cases:
            forms = {_norm_url(case["url"]), _norm_url(case["domain"])}
            forms |= {f"www.{f}" for f in list(forms) if f and not f.startswith("http")}
            hit = forms & wanted or {w for w in wanted if w and w in forms}
            if hit:
                picked.append(case)
                used |= hit
        missed = wanted - used
        if missed:
            raise InputError(
                f"--only 中有 {len(missed)} 项没有匹配到清单 URL: {', '.join(sorted(missed)[:5])}",
                "用完整 URL 或域名；指定项不会静默跳过",
            )
        cases = picked

    if limit is not None:
        if limit < 1:
            raise InputError("--limit 必须是正整数", "例如 --limit 3")
        cases = cases[:limit]
    return cases


def _load_pair(store, service_id: str) -> tuple[dict, dict, list[str]]:
    """读取当前上传/下载次序表；返回 (上传, 下载, 问题列表)。

    每张表都带 ``executable`` 标志（F01）：只有 status=verified、类型匹配、
    结构校验通过且步骤非空时才是 True。``problems`` 记录原因，供报告展示；
    调用方必须按 ``executable`` 判断，不能只看字典非空。
    """
    pair: dict[str, dict] = {}
    problems: list[str] = []
    for seq_type in ("upload", "download"):
        seq = store.current_sequence(service_id, seq_type) if service_id else None
        if seq is None:
            problems.append(f"{seq_type}:MISSING")
            pair[seq_type] = {}
            continue
        seq_problems = seq.problems()
        wrong_type = str(getattr(seq, "seq_type", "") or "") != seq_type
        if seq.status != "verified":
            problems.append(f"{seq_type}:NOT_VERIFIED({seq.status})")
        if wrong_type:
            problems.append(f"{seq_type}:TYPE_MISMATCH({getattr(seq, 'seq_type', '')})")
        if seq_problems:
            problems.append(f"{seq_type}:INVALID({'; '.join(seq_problems[:3])})")
        executable = (
            seq.status == "verified"
            and not wrong_type
            and not seq_problems
            and bool(seq.steps)
        )
        pair[seq_type] = {
            "sequence_id": seq.sequence_id,
            "version": seq.version,
            "status": seq.status,
            "steps": len(seq.steps),
            "source": seq.source,
            "executable": executable,
        }
    return pair.get("upload", {}), pair.get("download", {}), problems


def _pad_checks(checks: list[dict], reason: str) -> None:
    """把尚未执行的检查补成「未执行」项：固定 8 项便于横向比较，但不进分母。"""
    done = {c["name"] for c in checks}
    for name, _desc in CHECKS:
        if name not in done:
            checks.append(_check(name, False, reason, executed=False))


# --------------------------------------------------------------------------- #
# 执行单个用例
# --------------------------------------------------------------------------- #
def run_case(
    case: dict,
    *,
    store,
    manager,
    run_dir: Path,
    probe: dict,
    offline: bool,
    link_timeout_ms: int,
    download_timeout_ms: int,
) -> dict:
    started = time.time()
    checks: list[dict] = []
    service_id = case.get("service_id") or ""
    result = {
        "key": case["key"],
        "url": case["url"],
        "domain": case["domain"],
        "service_id": service_id,
        "source_row": case.get("source_row"),
        "status": "unknown",
        "reason": "",
        "checks": checks,
        "sequence": {},
        "probe": probe,
        "run_ids": {},
        "share_url": "",
        "elapsed": 0.0,
    }

    if not service_id:
        checks.append(_check("service_in_db", False, "清单 URL 在库中没有对应服务（未训练过）"))
        _pad_checks(checks, "无对应服务，未执行")
        result.update(status="skipped", reason="NO_SERVICE_IN_DB")
        result["elapsed"] = round(time.time() - started, 2)
        return result

    checks.append(_check("service_in_db", True))

    upload_seq, download_seq, problems = _load_pair(store, service_id)
    result["sequence"] = {"upload": upload_seq, "download": download_seq, "problems": problems}
    # F01：是否可执行只看 executable（verified + 类型 + 结构 + 非空），不看字典非空
    upload_ok = bool(upload_seq.get("executable"))
    download_ok = bool(download_seq.get("executable"))
    checks.append(
        _check(
            "sequence_upload_verified",
            upload_ok,
            "；".join(p for p in problems if p.startswith("upload")) or "上传次序表不可执行",
        )
    )
    checks.append(
        _check(
            "sequence_download_verified",
            download_ok,
            "；".join(p for p in problems if p.startswith("download")) or "下载次序表不可执行",
        )
    )

    if offline:
        ok = upload_ok and download_ok
        _pad_checks(checks, "OFFLINE：静态模式不执行网络步骤")
        result.update(
            status="ready" if ok else "blocked",
            reason="" if ok else "次序表缺失、未验证或结构非法，静态检查不可就绪",
        )
        result["elapsed"] = round(time.time() - started, 2)
        return result

    if not (upload_ok and download_ok):
        _pad_checks(checks, "前置次序表不可执行（未验证/结构非法/类型不符），未启动浏览器")
        result.update(status="skipped", reason="NO_EXECUTABLE_SEQUENCE")
        result["elapsed"] = round(time.time() - started, 2)
        return result

    case_dir = run_dir / "cases" / _safe_name(f"{case['domain']}-{probe['token']}")

    # ---- 上传回放 -------------------------------------------------------- #
    up: dict = {}
    try:
        up = replay_upload(
            service_id,
            probe["path"],
            store=store,
            manager=manager,
            run_dir=case_dir,
            output_dir=run_dir,
            link_timeout_ms=link_timeout_ms,
            share_verify_ms=max(link_timeout_ms, 20_000),
        )
    except TrainingError as exc:
        up = {"status": "failed", "error_code": getattr(exc, "code", "INPUT"), "error": exc.message}
    except Exception as exc:  # noqa: BLE001 - 单用例异常不能中断整轮
        up = {"status": "failed", "error_code": "UNEXPECTED_ERROR",
              "error": f"{type(exc).__name__}: {exc}"}

    result["run_ids"]["upload"] = up.get("run_id", "")
    result["share_url"] = up.get("share_url", "")
    ok_up = up.get("status") == "succeeded"
    checks.append(
        _check(
            "replay_upload_succeeded",
            ok_up,
            f"{up.get('error_code') or ''} {up.get('error') or ''}".strip() or "回放未成功",
            {"failed_step": up.get("failed_step"), "elapsed": up.get("elapsed")},
        )
    )
    checks.append(
        _check(
            "share_link_verified",
            bool(up.get("share_verified")),
            "新上下文复核未通过或没有拿到分享链接",
            {"share_host": urlsplit(result["share_url"]).netloc if result["share_url"] else ""},
        )
    )

    # ---- 下载回放 + 哈希校验 --------------------------------------------- #
    down: dict = {}
    if ok_up and result["share_url"]:
        try:
            down = replay_download(
                service_id,
                result["share_url"],
                run_dir,
                store=store,
                manager=manager,
                run_dir=case_dir,
                artifact_id=up.get("artifact_id", ""),
                expected_sha256=probe["sha256"],
                expected_size=probe["size_bytes"],
                timeout_ms=download_timeout_ms,
            )
        except TrainingError as exc:
            down = {"status": "failed", "error_code": getattr(exc, "code", "INPUT"),
                    "error": exc.message}
        except Exception as exc:  # noqa: BLE001
            down = {"status": "failed", "error_code": "UNEXPECTED_ERROR",
                    "error": f"{type(exc).__name__}: {exc}"}
        result["run_ids"]["download"] = down.get("run_id", "")
        ok_down = down.get("status") == "succeeded"
        checks.append(
            _check(
                "replay_download_succeeded",
                ok_down,
                f"{down.get('error_code') or ''} {down.get('error') or ''}".strip() or "回放未成功",
                {"failed_step": down.get("failed_step"), "elapsed": down.get("elapsed")},
            )
        )
        got_sha = str(down.get("download_sha256") or "")
        got_size = int(down.get("download_size") or 0)
        checks.append(
            _check(
                "hash_match",
                bool(ok_down and got_sha == probe["sha256"]
                     and got_size == probe["size_bytes"]),
                f"SHA-256 {got_sha[:12] or '空'} / 期望 {probe['sha256'][:12]}；"
                f"字节 {got_size} / 期望 {probe['size_bytes']}",
                {"downloaded_path": down.get("downloaded_path", "")},
            )
        )
    else:
        for name, _desc in CHECKS[5:7]:
            checks.append(_check(name, False, "上传回放未成功，未执行下载"))

    # ---- 数据库与证据 ---------------------------------------------------- #
    evidence_ok, evidence_reason = _verify_records(store, result["run_ids"], case_dir)
    checks.append(_check("db_runs_recorded", evidence_ok, evidence_reason))

    failed = [c for c in checks if not c["ok"]]
    result["status"] = "passed" if not failed else "failed"
    if failed:
        result["reason"] = f"{failed[0]['name']}: {failed[0]['reason']}"
    result["elapsed"] = round(time.time() - started, 2)
    return result


def _verify_records(store, run_ids: dict, case_dir: Path) -> tuple[bool, str]:
    """回放结果必须能在库里查到，且证据目录有文件；否则不算通过。"""
    for stage, run_id in run_ids.items():
        if not run_id:
            return False, f"{stage} 没有 run_id"
        run = store.get_run(run_id)
        if not run:
            return False, f"{stage} run 记录不存在: {run_id}"
        if run.get("status") != "succeeded":
            return False, f"{stage} run 状态为 {run.get('status')}"
    if not case_dir.exists():
        return False, "证据目录不存在"
    files = [p for p in case_dir.rglob("*") if p.is_file()]
    if not files:
        return False, "证据目录为空"
    return True, ""


# --------------------------------------------------------------------------- #
# 汇总
# --------------------------------------------------------------------------- #
def summarize(cases: list[dict], *, offline: bool, listed: int) -> dict:
    executed = [c for c in cases if c["status"] in ("passed", "failed")]
    passed = [c for c in executed if c["status"] == "passed"]
    skipped = [c for c in cases if c["status"] == "skipped"]
    ready = [c for c in cases if c["status"] == "ready"]
    blocked = [c for c in cases if c["status"] == "blocked"]
    # F05：覆盖率按**独立 URL** 计数；--repeat 不能让覆盖率超过 100%
    executed_urls = {c["url"] for c in executed}

    checks_total = sum(len(visible_checks(c)) for c in cases)
    checks_passed = sum(1 for c in cases for check in visible_checks(c) if check["ok"])

    reasons: dict[str, int] = {}
    for case in cases:
        if case["status"] in ("failed", "blocked"):
            code = case["reason"].split(":", 1)[0] or "UNKNOWN"
            reasons[code] = reasons.get(code, 0) + 1
    for case in skipped:
        reasons[case["reason"]] = reasons.get(case["reason"], 0) + 1

    denominator = len(executed)
    overall = round(len(passed) / denominator, 4) if denominator else None

    # F07：显式的通过/失败/未充分测试，不能把「全跳过/全阻塞」当成成功
    if len(executed) - len(passed) > 0:
        status = "failed"
    elif blocked or not passed or skipped:
        status = "incomplete"
    else:
        status = "passed"

    # 操作序列视角：上传/下载各算一条，单独报「条款级」通过率
    sequence_rows: list[dict] = []
    for case in cases:
        for seq_type in ("upload", "download"):
            info = (case.get("sequence") or {}).get(seq_type) or {}
            if not info:
                continue
            run_id = case["run_ids"].get(seq_type, "")
            check_name = f"replay_{seq_type}_succeeded"
            chk = next((x for x in case["checks"] if x["name"] == check_name), None)
            sequence_rows.append(
                {
                    "url": case["url"],
                    "service_id": case["service_id"],
                    "seq_type": seq_type,
                    "sequence_id": info.get("sequence_id", ""),
                    "version": info.get("version"),
                    "executed": bool(run_id),
                    "status": "passed" if (chk and chk["ok"]) else
                              ("failed" if run_id else "not_executed"),
                    "reason": (chk or {}).get("reason", ""),
                    "run_id": run_id,
                }
            )
    seq_executed = [r for r in sequence_rows if r["executed"]]
    seq_passed = [r for r in seq_executed if r["status"] == "passed"]

    return {
        "mode": "offline" if offline else "live",
        "status": status,
        "counts": {
            "listed_urls": listed,
            "cases": len(cases),
            "executed": len(executed),
            "executed_urls": len(executed_urls),
            "passed": len(passed),
            "failed": len(executed) - len(passed),
            "skipped": len(skipped),
            "ready": len(ready),
            "blocked": len(blocked),
        },
        "rates": {
            "overall_success_rate": {
                "value": overall,
                "numerator": len(passed),
                "denominator": denominator,
                "formula": "通过用例数 ÷ 已执行用例数（重复执行计入分母）",
            },
            "check_pass_rate": {
                "value": round(checks_passed / checks_total, 4) if checks_total else None,
                "numerator": checks_passed,
                "denominator": checks_total,
                "formula": "通过检查项 ÷ 已执行检查项（未执行项不计入）",
            },
            "coverage_rate": {
                "value": round(len(executed_urls) / listed, 4) if listed else None,
                "numerator": len(executed_urls),
                "denominator": listed,
                "formula": "已执行独立 URL 数 ÷ 清单 URL 数（--repeat 不重复计数）",
            },
            "readiness_rate": {
                "value": round((len(ready) / len(cases)), 4) if (offline and cases) else None,
                "numerator": len(ready),
                "denominator": len(cases) if offline else 0,
                "formula": "就绪用例数 ÷ 用例数（仅 offline）",
            },
        },
        "failures_by_reason": dict(sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))),
        "sequences": {
            "rows": sequence_rows,
            "counts": {
                "total": len(sequence_rows),
                "executed": len(seq_executed),
                "passed": len(seq_passed),
                "failed": len(seq_executed) - len(seq_passed),
            },
            "rate": {
                "value": round(len(seq_passed) / len(seq_executed), 4) if seq_executed else None,
                "numerator": len(seq_passed),
                "denominator": len(seq_executed),
                "formula": "通过的序列数 ÷ 已执行序列数（上传/下载各算一条）",
            },
        },
        "by_url": _by_url(cases),
    }


def render_markdown(report: dict) -> str:
    counts = report["totals"]["counts"]
    rates = report["totals"]["rates"]
    repro = report["reproducible"]
    lines = [
        "# 自动化回归测试报告",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 模式：{report['totals']['mode']}（live=真实回放并校验哈希；offline=仅静态检查）",
        f"- 网址数据：`{repro['input_file']}`（SHA-256 `{repro['input_sha256'][:16]}…`）",
        f"- 操作序列库：`{repro['db_path']}`（运行前 SHA-256 `{repro['db_sha256'][:16]}…`）",
        f"- 复现命令：`{repro['command']}`",
        f"- 种子：{repro['seed']}；测试文件字节数：{repro['file_size']}；"
        f"重复次数：{repro['repeat']}",
        "",
        "## 总体",
        "",
        "| 指标 | 数值 | 说明 |",
        "| --- | ---: | --- |",
        f"| 清单 URL | {counts['listed_urls']} | 筛查清单去重后的有效条目 |",
        f"| 用例总数 | {counts['cases']} | 清单 URL × 重复次数 |",
        f"| 已执行 | {counts['executed']} | 真正跑了回放的用例 |",
        f"| 通过 | {counts['passed']} | 全部必需检查通过 |",
        f"| 失败 | {counts['failed']} | 至少一项检查失败 |",
        f"| 跳过 | {counts['skipped']} | 没有已验证次序表，未执行 |",
    ]
    if report["totals"]["mode"] == "offline":
        lines += [
            f"| 就绪 | {counts['ready']} | 次序表齐全且通过结构校验 |",
            f"| 阻塞 | {counts['blocked']} | 次序表缺失或未验证 |",
        ]
    lines += [
        "",
    ]
    if report["totals"]["mode"] == "offline":
        readiness = rates["readiness_rate"]
        lines += [
            f"**就绪率 = {readiness['numerator']} ÷ {readiness['denominator']} = "
            f"{_pct(readiness['value'])}**（{readiness['formula']}；未联网，不校验哈希）",
            "",
        ]
    else:
        lines += [
            f"**总体成功率 = {rates['overall_success_rate']['numerator']} ÷ "
            f"{rates['overall_success_rate']['denominator']} = "
            f"{_pct(rates['overall_success_rate']['value'])}**"
            f"（{rates['overall_success_rate']['formula']}）",
            "",
        ]
    lines += [
        f"检查项通过率：{_pct(rates['check_pass_rate']['value'])}"
        f"（{rates['check_pass_rate']['numerator']}/{rates['check_pass_rate']['denominator']}）；"
        f"覆盖率：{_pct(rates['coverage_rate']['value'])}"
        f"（{rates['coverage_rate']['numerator']}/{rates['coverage_rate']['denominator']}）",
        "",
        "## 逐网址结果",
        "",
        "| URL | 状态 | 通过检查 | 成功率 | 失败原因 |",
        "| --- | --- | ---: | ---: | --- |",
    ]
    for row in report["totals"]["by_url"]:
        lines.append(
            f"| {row['url']} | {row['status']} | {row['checks_passed']}/{row['checks_total']} "
            f"| {_pct(row['pass_rate'])} | {_escapeless(row['reason'])} |"
        )
    if not report["totals"]["by_url"]:
        lines.append("| （无用例） | - | - | - | - |")

    seq = report["totals"]["sequences"]
    executed_rows = [r for r in seq["rows"] if r["executed"]]
    lines += ["", "## 操作序列执行明细", ""]
    lines.append(
        f"序列通过率：{_pct(seq['rate']['value'])}"
        f"（{seq['rate']['numerator']}/{seq['rate']['denominator']}，"
        f"总序列 {seq['counts']['total']} 条）"
    )
    if executed_rows:
        lines += [
            "",
            "| URL | 类型 | 版本 | 状态 | run_id | 失败原因 |",
            "| --- | --- | ---: | --- | --- | --- |",
        ]
        for row in executed_rows:
            lines.append(
                f"| {row['url']} | {row['seq_type']} | {row['version'] or '-'} "
                f"| {row['status']} | {row['run_id']} | {_escapeless(row['reason'])} |"
            )
    else:
        lines.append(
            "本轮未执行序列（offline 静态模式）"
            if report["totals"]["mode"] == "offline"
            else "本轮没有执行任何操作序列（缺少已验证次序表）"
        )

    lines += ["", "## 失败/跳过原因分布", ""]
    if report["totals"]["failures_by_reason"]:
        lines += ["| 原因 | 数量 |", "| --- | ---: |"]
        for key, value in report["totals"]["failures_by_reason"].items():
            lines.append(f"| {key} | {value} |")
    else:
        lines.append("无。")

    lines += [
        "",
        "## 可复现说明",
        "",
        "- 用例按（来源行号, URL）固定排序，重复执行顺序一致；",
        "- 测试文件内容由 seed + 用例键 + 重复序号生成，不含时间戳，重跑 SHA-256 相同；",
        "- 每个用例的 run_id、文件哈希、失败步骤见 `report.json` 与 `cases.csv`；",
        "- 数据库会因回放刷新 `last_passed_at` 而变化，报告只记录运行前指纹。",
        "",
    ]
    return "\n".join(lines)


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def _escapeless(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ")


def _by_url(cases: list[dict]) -> list[dict]:
    """按 URL 聚合（F05）：--repeat 只增加 attempts，不增加分母条目。"""
    order: list[str] = []
    groups: dict[str, list[dict]] = {}
    for case in cases:
        url = case["url"]
        if url not in groups:
            groups[url] = []
            order.append(url)
        groups[url].append(case)

    rows: list[dict] = []
    for url in order:
        group = groups[url]
        checks = [c for case in group for c in visible_checks(case)]
        passed = sum(1 for c in checks if c["ok"])
        failed = any(case["status"] == "failed" for case in group)
        statuses = [case["status"] for case in group]
        rows.append(
            {
                "url": url,
                "domain": group[0]["domain"],
                "status": "failed" if failed else statuses[0],
                "attempts": len(group),
                "repeats": sorted({int(case.get("repeat") or 0) for case in group}),
                "checks_passed": passed,
                "checks_total": len(checks),
                "pass_rate": round(passed / len(checks), 4) if checks else None,
                "reason": next((case["reason"] for case in group if case["reason"]), ""),
            }
        )
    return rows


def write_reports(report: dict, out_dir: Path) -> dict[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "report.json"
    md_path = out_dir / "report.md"
    csv_path = out_dir / "cases.csv"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")

    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["url", "domain", "service_id", "status", "repeat", "checks_passed",
             "checks_total", "pass_rate", "reason", "upload_run_id", "download_run_id",
             "elapsed_seconds"]
        )
        for case in report["cases"]:
            checks = visible_checks(case)
            passed = sum(1 for c in checks if c["ok"])
            writer.writerow(
                [
                    case["url"],
                    case["domain"],
                    case["service_id"],
                    case["status"],
                    case.get("repeat", 0),
                    passed,
                    len(checks),
                    round(passed / len(checks), 4) if checks else "",
                    case["reason"],
                    case["run_ids"].get("upload", ""),
                    case["run_ids"].get("download", ""),
                    case["elapsed"],
                ]
            )
    return {"json": str(json_path), "markdown": str(md_path), "csv": str(csv_path)}


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def _assert_schema_readable(db_path: Path) -> None:
    """离线模式只读校验已有 schema（F08）：不建表、不迁移、不写 schema_meta。"""
    uri = f"file:{db_path.as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise InputError(f"无法只读打开数据库: {db_path}（{exc}）", "检查 --db 路径与文件权限")
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    except sqlite3.Error as exc:
        raise InputError(f"读取数据库结构失败: {exc}", "确认这是本项目的 SQLite 库")
    finally:
        conn.close()
    missing = [t for t in ("services", "sequences") if t not in tables]
    if missing:
        raise InputError(
            f"离线模式要求库中已有 {', '.join(missing)} 表（不会自动迁移）",
            "先在线运行一次让库完成迁移，或显式执行迁移后再做离线检查",
        )


def _snapshot_db(source: Path, dest: Path) -> Path:
    """用 SQLite backup API 生成在线验收的工作副本（F08）：源库只读，不被改写。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    return dest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m training.verify_all",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="自动化回归测试：按已收集的网址与操作序列逐条回放并验收",
        epilog=(
            "示例:\n"
            "  python -m training.verify_all --offline --db training/output/_acceptance/live_full/training.db\n"
            "  python -m training.verify_all --db training/output/_acceptance/live_full/training.db --limit 3\n"
        ),
    )
    parser.add_argument("--db", help="操作序列数据库，默认 <output-dir>/training.db")
    parser.add_argument("--input", dest="input_path", help="网址清单 xlsx，默认 网址筛查_可用清单结果.xlsx")
    parser.add_argument("--sheet", help="工作表名，默认自动选择")
    parser.add_argument("--output-dir", help="报告与证据输出目录，默认 training/output/verify_runs")
    parser.add_argument("--label", help="给本次运行加标签（写进报告目录名）")
    parser.add_argument("--only", help="只测指定 URL/域名，逗号分隔")
    parser.add_argument("--only-file", help="只测文件中的 URL/域名，每行一个")
    parser.add_argument("--limit", type=int, help="最多测 N 个用例（排序后截取）")
    parser.add_argument("--repeat", type=int, default=1, help="同一用例重复次数，默认 1")
    parser.add_argument("--seed", type=int, default=7, help="测试文件生成种子，默认 7")
    parser.add_argument("--file-size", type=int, default=DEFAULT_FILE_SIZE, help="测试文件字节数，默认 2048")
    parser.add_argument("--link-timeout", type=float, default=30.0, help="上传后等待分享链接的秒数")
    parser.add_argument("--nav-timeout", type=float, default=20.0, help="打开站点首页/分享页的导航超时秒数")
    parser.add_argument("--download-timeout", type=float, default=60.0, help="下载动作超时秒数")
    parser.add_argument(
        "--offline", action="store_true",
        help="只做静态检查，不启动浏览器；不执行回放，状态为 incomplete（退出码 8）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.repeat < 1:
        print("[错误] --repeat 必须是正整数", file=sys.stderr)
        return 3
    if args.limit is not None and args.limit < 1:
        print("[错误] --limit 必须是正整数", file=sys.stderr)
        return 3

    from training import store as store_module

    try:
        input_path = Path(args.input_path).expanduser() if args.input_path else Path(CONFIG["input_xlsx"])
        loaded = load_services(str(input_path), sheet=args.sheet, limit=None)
        if not loaded.services:
            raise InputError("没有加载到任何有效 URL", "检查清单内容或 --sheet")

        default_db = Path(CONFIG["db_path"])
        out_root = Path(args.output_dir).expanduser() if args.output_dir else Path(CONFIG["output_dir"]) / "verify_runs"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        label = f"-{_safe_name(args.label)}" if args.label else ""
        run_dir = out_root / f"{stamp}{label}"
        run_dir.mkdir(parents=True, exist_ok=True)
        set_output_dir(run_dir)
        db_path = Path(args.db).expanduser() if args.db else default_db
        if not db_path.is_absolute():
            db_path = (Path.cwd() / db_path).resolve()
        if not db_path.is_file():
            raise InputError(f"数据库不存在: {db_path}", "检查 --db 路径")
        CONFIG["db_path"] = str(db_path)
        if args.nav_timeout > 0:
            CONFIG["nav_timeout_ms"] = int(args.nav_timeout * 1000)

        db_before = _sha256_file(CONFIG["db_path"])
        snapshot_path = ""
        if args.offline:
            # F08：离线只读，绝不 init_db（不迁移、不写 schema_meta、不建表）
            _assert_schema_readable(db_path)
            CONFIG["db_path"] = str(db_path)
        else:
            # F08：在线默认快照隔离，回放产生的 runs/artifacts 只写工作副本
            snapshot = _snapshot_db(db_path, run_dir / "db_snapshot.sqlite")
            CONFIG["db_path"] = str(snapshot)
            snapshot_path = str(snapshot)
            store_module.init_db(backup_history=False)

        targets = [t.strip() for t in (args.only or "").split(",") if t.strip()]
        if args.only_file:
            file = Path(args.only_file).expanduser()
            if not file.is_file():
                raise InputError(f"指定列表文件不存在: {file}", "检查 --only-file")
            targets += [
                line.strip() for line in file.read_text(encoding="utf-8", errors="ignore").splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
        cases = build_cases(loaded, store_module, targets=targets, limit=args.limit)
        if not cases:
            raise InputError("筛选后没有用例", "去掉 --only/--limit，或检查清单")

        probes_dir = run_dir / "probes"
        manager = SessionManager() if not args.offline else None
        results: list[dict] = []
        try:
            for index, case in enumerate(cases, start=1):
                for rep in range(args.repeat):
                    probe = make_probe_file(
                        probes_dir,
                        seed=args.seed,
                        case_key=case["key"],
                        repeat=rep,
                        size=args.file_size,
                    )
                    result = run_case(
                        case,
                        store=store_module,
                        manager=manager,
                        run_dir=run_dir,
                        probe=probe,
                        offline=args.offline,
                        link_timeout_ms=int(args.link_timeout * 1000),
                        download_timeout_ms=int(args.download_timeout * 1000),
                    )
                    result["repeat"] = rep
                    results.append(result)
                    shown = visible_checks(result)
                    print(
                        f"[{index:>3}/{len(cases)}] rep={rep} {result['status']:<8} "
                        f"{result['domain']:<24} "
                        f"{sum(1 for c in shown if c['ok'])}/{len(shown)} "
                        f"{result['reason'][:60]}"
                    )
        finally:
            if manager is not None:
                manager.close()

        totals = summarize(results, offline=args.offline, listed=len(loaded.services))
        command = "python -m training.verify_all " + " ".join(sys.argv[1:])
        report = {
            "schema": "verify_report/1",
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "reproducible": {
                "command": command.strip(),
                "seed": args.seed,
                "repeat": args.repeat,
                "file_size": args.file_size,
                "ordering": "source_row, url",
                "input_file": str(input_path),
                "input_sha256": _sha256_file(input_path),
                "db_path": str(db_path),
                "db_sha256": db_before,
                "db_snapshot": snapshot_path,
                "note": "运行前指纹来自源库；在线模式在快照上回放，源库不被改写",
            },
            "totals": totals,
            "status": totals["status"],
            "cases": results,
        }
        paths = write_reports(report, run_dir)
        counts = totals["counts"]
        rate = totals["rates"]["overall_success_rate"]["value"]
        print()
        if args.offline:
            ready_rate = totals["rates"]["readiness_rate"]["value"]
            print(
                f"[结果] 用例 {counts['cases']}，就绪 {counts['ready']}，"
                f"阻塞 {counts['blocked']}；就绪率 {_pct(ready_rate)}（静态检查，未联网）"
            )
        else:
            seq_rate = totals["sequences"]["rate"]
            print(
                f"[结果] 执行 {counts['executed']}，通过 {counts['passed']}，失败 {counts['failed']}，"
                f"跳过 {counts['skipped']}；总体成功率 {_pct(rate)}；"
                f"序列通过率 {_pct(seq_rate['value'])}"
                f"（{seq_rate['numerator']}/{seq_rate['denominator']}）"
            )
        print(f"[结果] JSON: {paths['json']}")
        print(f"[结果] Markdown: {paths['markdown']}")
        print(f"[结果] CSV: {paths['csv']}")
        # F07：通过 / 失败 / 未充分测试三态；全跳过、全阻塞、零执行都不是成功
        if counts["failed"]:
            code = EXIT_FAILED
        elif counts["blocked"] or not counts["executed_urls"] or not counts["passed"]:
            code = EXIT_INCOMPLETE
        else:
            code = 0
        print(
            f"[结果] 状态: {totals['status']}；退出码 {code}"
            + ("（存在跳过项：业务允许，但不报告为完整通过）" if code == 0 and counts["skipped"] else "")
        )
        return code
    except TrainingError as exc:
        print(f"[错误] {exc.render()}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("\n[中断] 用户取消", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())

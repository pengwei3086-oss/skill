#!/usr/bin/env python3
"""T13：把一批全量评估结果导出成 `eval.csv` / `eval.json`（协议 §7）。

输入（只读，不改任何原始数据）：

- ``--checkpoint``：批次检查点 ``runs/<batch>/batch_checkpoint.json``，逐站的状态与 detail；
- ``--run-summary``：一次或多次 ``run_summary.json``（可以是文件、目录，或 run 根目录，
  目录会递归找 ``run_summary.json``），用来补齐序列版本、哈希、证据路径。

输出（写到 ``--out-dir``，默认与 checkpoint 同目录）：

- ``eval.csv``：固定列序、**UTF-8 无 BOM**，一行一站；``row`` 是**台账序号**
  （= checkpoint 的 ``source_row - 1``，T13c）；
- ``eval.json``：批次元信息 + ``sites`` 数组 + ``counts``（按 level 计数）；
  ``sites[]`` 同时保留 ``row``（序号）与 ``source_row``（xlsx 物理行号）。

为什么要有这个脚本：协议 §3 定的 10 个字段散在 checkpoint 的 ``detail`` 和
run_summary 的 ``results`` 里，手抄一遍必然出现口径漂移。导出只做**搬运与枚举校验**，
不重新判站点——level 有显式值就原样用，没有才按下面的规则推导。

level 推导（显式 ``detail.level`` / ``item.level`` 优先）：

| 条件 | level |
| --- | --- |
| ``storage_policy == p2p_sender_online`` | ``P2P`` |
| ``AUTH_REQUIRED`` / ``CAPTCHA_REQUIRED`` / ``PAYMENT_REQUIRED`` / status=blocked | ``BLOCKED`` |
| 挑战页（title 含 ``Just a moment`` / ``Checking your browser`` / ``Перевірка безпеки``，或 403 + Cloudflare 特征；T20） | ``BLOCKED`` + ``CHALLENGE_PAGE`` |
| ``ENV_FLAKY`` / ``NETWORK_ERROR`` / ``SHARE_LINK_UNREACHABLE`` 或 ``share_probe.env_flaky`` | ``ENV`` |
| 哈希一致（工具下载；replay 批次记 ``L3-D``） | ``L3-T`` / ``L3-D`` |
| 分享页校验通过（``share_verified`` 或 ``link_state=ok``） | ``L2+`` |
| 上传完成但链接未通过/已失效 | ``L2`` |
| 工具侧失败（定位器/规划/取链/超时） | ``TOOL`` |
| 未识别上传入口，**且没有任何正向读取失败证据** | ``L0`` |
| 未识别上传入口，但页面有 `FRAME_EVALUATE_FAILED` / `FILE_INPUT_NOT_COLLECTED`（T14） | ``TOOL`` |
| 未识别上传入口，但页面有跨域 `SecurityError` / shadow 读取异常（T15/T16） | ``TOOL`` |
| 只有 `CLOSED_SHADOW_ROOT_POSSIBLE`（猜测，T16） | ``L0`` + JSON `note` 标 `shadow_possible=true` |
| 只有计划、未上传 | ``L1`` |

``L3-F``（上传 + 无 Cookie 独立取回 + 哈希一致，如 uploadf）**不自动推导**：
它需要人工取回证据，导出时请在 batch item 的 ``detail`` 里写 ``"level": "L3-F"``
并附 ``detail.direct_fetch``（链接、字节数、sha256、日期）。

退出码：0 成功；2 枚举/输入校验失败；3 行数断言失败；4 参数或文件读取失败。

运行：``python scripts/export_eval.py --checkpoint <...> --run-summary <...>``
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

#: 协议 §3 的固定列序，不要改顺序（下游按位置解析）
#: T13c：`row` 不再是 xlsx 物理行号，而是**台账序号**（= ``source_row - 1``）。
#: 原因：清单第 1 行是表头，物理行号恒比序号大 1，按物理行号做 156 汇总会整体错位；
#: 切片文件（rows21_40.xlsx）更会把序号重编成 1..N。列名保持不变，语义写在协议 §3。
COLUMNS = (
    "row", "url", "level", "sequence_id", "version",
    "status", "reason", "evidence", "date", "exit_ip",
)

#: 全量台账的数据行数（协议 §1）。行数等于这个值时，额外断言序号必须是 1..156。
FULL_ROWS = 156

LEVELS = ("L0", "L1", "L2", "L2+", "L3-T", "L3-F", "L3-D", "BLOCKED", "P2P", "ENV", "TOOL",
          # T21（F-R7-04）：被选进批次但没执行到的 target。必须显式落这个 level，
          # 不能让 coverage 里继续沿用上一批的 L1（那等于把「没跑」写成「有入口」）。
          "NOT_EXECUTED")

#: reason 只允许错误码，自由文本进 note（协议 §3）。新增错误码时**先加到这里**。
REASONS = frozenset({
    "OK",
    "PLANNED",
    "NOT_EXECUTED",
    # 入口/计划
    "NO_UPLOAD_ENTRY", "NO_SUBMIT_CONTROL", "PLAN_FAILED", "INVALID_PLAN",
    "TOOL_FRAME_ERROR", "TOOL_DOM_UNREADABLE", "SUBMIT_FORM_MISMATCH",
    "SUBMIT_CONTROL_DISABLED",
    "RULE_PLAN_INVALID", "UNSUPPORTED_PLAN",
    # 执行
    "LOCATOR_NOT_FOUND", "LOCATOR_AMBIGUOUS", "EXECUTION_ERROR", "EXECUTION_FAILED",
    "MISSING_VARIABLE", "MISSING_ARTIFACT", "TIMEOUT",
    # 取链/校验
    "LINK_NOT_FOUND", "LINK_CONSUMED", "SHARE_LINK_NOT_VERIFIED", "SHARE_LINK_DEAD",
    "SHARE_LINK_UNREACHABLE", "SHARE_LINK_MISSING",
    # 环境
    "ENV_FLAKY", "NETWORK_ERROR",
    # 阻断
    "AUTH_REQUIRED", "CAPTCHA_REQUIRED", "PAYMENT_REQUIRED", "CHALLENGE_PAGE",
    # 存储形态
    "P2P_SENDER_ONLINE",
    # 下载/哈希
    "DOWNLOAD_FAILED", "NO_DOWNLOAD_ENTRY", "HASH_MISMATCH", "SIZE_MISMATCH",
    # 其它
    "DB_ERROR", "UNEXPECTED_ERROR",
})

BLOCKED_CODES = {"AUTH_REQUIRED", "CAPTCHA_REQUIRED", "PAYMENT_REQUIRED"}
ENV_CODES = {"ENV_FLAKY", "NETWORK_ERROR", "SHARE_LINK_UNREACHABLE"}
TOOL_CODES = {
    "TOOL_FRAME_ERROR", "TOOL_DOM_UNREADABLE", "SUBMIT_FORM_MISMATCH",
    "SUBMIT_CONTROL_DISABLED",
    "LOCATOR_NOT_FOUND", "LOCATOR_AMBIGUOUS", "INVALID_PLAN", "RULE_PLAN_INVALID",
    "NO_SUBMIT_CONTROL", "MISSING_VARIABLE", "MISSING_ARTIFACT", "TIMEOUT",
    "LINK_NOT_FOUND", "EXECUTION_ERROR", "EXECUTION_FAILED", "UNSUPPORTED_PLAN",
    "UNEXPECTED_ERROR", "DB_ERROR",
}
#: 上传已完成、只是链接侧没拿到（仍算 L2）
UPLOADED_CODES = {"SHARE_LINK_NOT_VERIFIED", "SHARE_LINK_DEAD", "LINK_CONSUMED",
                  "NO_DOWNLOAD_ENTRY", "DOWNLOAD_FAILED", "HASH_MISMATCH", "SIZE_MISMATCH"}


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"[错误] 读不了 {path}: {type(exc).__name__}: {exc}") from exc


def _iter_summaries(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    if target.is_dir():
        return sorted(target.rglob("run_summary.json"))
    return []


def _load_results(targets: list[str]) -> list[dict]:
    records: list[dict] = []
    for raw in targets:
        path = Path(raw)
        for file in _iter_summaries(path):
            data = _read_json(file)
            for result in data.get("results") or []:
                records.append({
                    "mode": str(data.get("mode") or ""),
                    "batch_run_id": str(data.get("batch_run_id") or ""),
                    "source": file,
                    "result": result,
                })
    return records


def _score(result: dict) -> tuple:
    """同一站点多次运行时，挑证据最强的那条。"""
    return (
        1 if _hash_matched(result) else 0,
        1 if result.get("share_verified") else 0,
        1 if result.get("share_link_found") else 0,
        1 if result.get("status") == "succeeded" else 0,
        len(json.dumps(result, ensure_ascii=False)),
    )


def _hash_matched(result: dict) -> bool:
    verification = result.get("verification") or {}
    if verification.get("hash_matched") is not None:
        return bool(verification["hash_matched"])
    if result.get("hash_matched") is not None:
        return bool(result["hash_matched"])
    original = result.get("sha256_original") or ""
    downloaded = result.get("download_sha256") or ""
    return bool(original and downloaded and original == downloaded)


def _pick_result(item: dict, records: list[dict]) -> dict:
    """按 service_id → 精确 URL → 域名 的顺序找这个站点的最强结果。"""
    service_id = item.get("service_id") or ""
    url = (item.get("entry_url") or "").rstrip("/")
    domain = (item.get("domain") or "").lower()

    def candidates(predicate):
        return [rec["result"] for rec in records if predicate(rec["result"])]

    for predicate in (
        lambda r: service_id and r.get("service_id") == service_id,
        lambda r: url and (r.get("url") or "").rstrip("/") == url,
        lambda r: domain and (r.get("domain") or "").lower() == domain,
    ):
        pool = candidates(predicate)
        if pool:
            return max(pool, key=_score)
    return {}


def _relative_to(path: Path, root: Path) -> str:
    """把绝对路径压成「相对输出根」的 POSIX 路径；不在根下返回空串。"""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return ""


def _short_evidence(
    result: dict, item: dict, run_dir: Path, run_rel: str, output_root: Path
) -> tuple[str, bool]:
    """证据路径按三级回退（T13b），返回 (相对路径, 是否缺失)。

    1. ``run_summary`` / ``detail`` 里的 ``evidence_dir``；
    2. 计划文件 ``<run_dir>/plans/<domain>_upload_v1.json``（plan 批次没有 run_summary）；
    3. 批次目录本身（说明「证据在这批里」，但没细到单站）。

    都取不到才返回空串，并让调用方在 JSON 里标 ``evidence_missing``。
    **绝不返回绝对路径**——协议 §3 要求相对「本轮 output 根」。
    """
    raw = str(result.get("evidence_dir") or "")
    if not raw:
        detail = item.get("detail") or {}
        raw = str(detail.get("evidence_dir") or "")
    if raw:
        cleaned = raw.strip()
        if not Path(cleaned).is_absolute():
            return cleaned.strip("/"), False
        path = Path(cleaned)
        rel = _relative_to(path, output_root)
        if rel:
            return rel, False
        if path.is_file():
            rel = _relative_to(path.parent, output_root)
            if rel:
                return rel, False
        parts = [p for p in path.parts if p not in ("\\", "/")]
        if "runs" in parts:
            index = parts.index("runs")
            return "/".join(parts[index:]), False
        return "/".join(parts[-4:]), False

    domain = str(item.get("domain") or "")
    plan = run_dir / "plans" / f"{domain}_upload_v1.json"
    if domain and plan.is_file():
        return f"{run_rel}/plans/{plan.name}", False
    # 批次目录回退只认「真的是跑过的一批」（有 batch.jsonl 或 plans/），
    # 空目录里拼个路径出来等于伪造证据。
    if (run_dir / "batch.jsonl").is_file() or (run_dir / "plans").is_dir():
        return run_rel, False
    return "", True


def _frame_error_text(item: dict, result: dict) -> str:
    """T14 / T15：把「页面有一部分读不到」的痕迹拼起来。

    新数据有 error_code，老数据只有文案。重导历史批次时不能靠 code 判断，
    只能把 item.error / detail.note / result.error 和细节列表全拼起来找。
    """
    detail = item.get("detail") or {}
    parts = [str(item.get("error") or ""), str(detail.get("note") or ""),
             str(result.get("error") or ""), str(result.get("error_message") or "")]
    parts += [str(x) for x in (detail.get("frame_errors") or [])]
    parts += [str(x) for x in (detail.get("unreadable") or [])]
    return " ".join(part for part in parts if part)


#: T16：「读不到」只认**正向失败证据**（协议 §2）。
#: `CLOSED_SHADOW_ROOT_POSSIBLE` 是「没文件框 + 有自定义元素」推出来的**猜测**，
#: 不能当 TOOL 证据（R6 批 5 的 next-route-announcer / astro-island 就是这么误判的）。
#: 猜测只进 note（`shadow_possible=true`），站点仍按纯净 `NO_UPLOAD_ENTRY` 落 L0。
_FRAME_MARKERS = ("FRAME_EVALUATE_FAILED", "FILE_INPUT_NOT_COLLECTED")
_DOM_MARKERS = ("SecurityError", "SHADOW_READ_FAILED", "跨域读取失败")
_POSSIBLE_MARKERS = ("CLOSED_SHADOW_ROOT_POSSIBLE", "closed shadow root", "SHADOW_ROOT")


def _is_frame_marker(text: str) -> bool:
    """frame 读取失败要有 frame 语境（「无法读取」单独出现不算）。"""
    if any(marker in text for marker in _FRAME_MARKERS):
        return True
    return "无法读取" in text and "frame" in text.lower()


def _unreadable_kind(item: dict, result: dict) -> str:
    """返回 ``TOOL_FRAME_ERROR`` / ``TOOL_DOM_UNREADABLE`` / ``""``。

    只认真实读取失败；`CLOSED_SHADOW_ROOT_POSSIBLE` 这类猜测不在此列。
    顺序固定：先认 frame（要有 frame 语境），再认跨域 / shadow 读取异常。
    """
    text = _frame_error_text(item, result)
    if _is_frame_marker(text):
        return "TOOL_FRAME_ERROR"
    if any(marker in text for marker in _DOM_MARKERS):
        return "TOOL_DOM_UNREADABLE"
    return ""


def _has_dom_unreadable(item: dict, result: dict) -> bool:
    return bool(_unreadable_kind(item, result))


def _shadow_possible(item: dict, result: dict) -> bool:
    """T16：是否只有「可能存在 closed shadow root」这种猜测（不构成 TOOL 证据）。"""
    detail = item.get("detail") or {}
    planning = detail.get("planning") or {}
    if detail.get("shadow_possible") is True or planning.get("shadow_possible") is True:
        return True
    text = _frame_error_text(item, result)
    return any(marker in text for marker in _POSSIBLE_MARKERS)


#: T20：挑战页 title 片段（小写比对）。这三条是 Cloudflare / 乌克兰反爬网关的
#: 实际标题（R6 批 7/8 的 up6.cc / veilshare.com / u.ua），旧规则把它们当
#: `NO_UPLOAD_ENTRY` → L0，等于把「站点挡住了」误读成「站点没入口」。
_CHALLENGE_TITLES = (
    "just a moment",
    "checking your browser",
    "перевірка безпеки",
)
#: 403 + 这些特征才算挑战页；单独 403 不够（可能是站点自己的鉴权）
_CLOUDFLARE_MARKERS = (
    "cloudflare", "cf-ray", "cf-browser-verification", "cf_chl_opt",
    "attention required", "ray id", "__cf_chl_",
)


def _challenge_page(item: dict, result: dict) -> str:
    """返回挑战页证据串；不是挑战页返回空串。

    只读 checkpoint / run_summary 里已有的字段，不联网、不重新判站点：
    - title 命中三条之一即成立；
    - 或 HTTP 403 且文本/响应头带 Cloudflare 特征。
    """
    detail = item.get("detail") or {}
    obs = detail.get("observation") or {}
    result_obs = result.get("observation") or {}
    title = str(obs.get("title") or result_obs.get("title") or "")
    if any(marker in title.lower() for marker in _CHALLENGE_TITLES):
        return f"title={title[:60]}"

    status = result.get("status_code") or result.get("last_status") or obs.get("status") or 0
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = 0
    blob = " ".join(str(x) for x in (
        result.get("error") or "", item.get("error") or "",
        result.get("body") or "", obs.get("text") or "",
        result_obs.get("text") or "",
    )).lower()
    if status == 403 and any(marker in blob for marker in _CLOUDFLARE_MARKERS):
        return "HTTP 403 + Cloudflare 特征"
    return ""


def _derive_reason(item: dict, result: dict) -> str:
    detail = item.get("detail") or {}
    explicit = str(detail.get("reason") or "").upper()
    if explicit:
        return explicit
    if _challenge_page(item, result):
        return "CHALLENGE_PAGE"
    code = str(item.get("error_code") or result.get("error_code") or "").upper()
    if code == "NO_UPLOAD_ENTRY":
        # T14 / T15：这个「没有入口」可能是读不到 iframe / shadow root 造成的，
        # 按工具侧失败记，不能算「站点不支持」。
        kind = _unreadable_kind(item, result)
        if kind:
            return kind
    if code == "TOOL_DOM_UNREADABLE" and not _unreadable_kind(item, result):
        # T16：旧批次（T15 时）把 `CLOSED_SHADOW_ROOT_POSSIBLE` 记成了 TOOL_DOM_UNREADABLE。
        # 那条证据只是猜测，回退成真正的结论：没有入口。
        return "NO_UPLOAD_ENTRY"
    if code:
        return code
    status = str(item.get("status") or result.get("status") or "").lower()
    if status in ("pending", ""):
        return "NOT_EXECUTED"
    if status == "planned":
        return "PLANNED"
    if status in ("succeeded", "downloaded", "passed", "ok"):
        return "OK"
    return "NOT_EXECUTED"


def _derive_level(item: dict, result: dict, batch_mode: str) -> str:
    detail = item.get("detail") or {}
    explicit = str(detail.get("level") or item.get("level") or "").upper()
    if explicit in LEVELS:
        return explicit

    probe = detail.get("share_probe") or result.get("share_probe") or {}
    code = str(item.get("error_code") or result.get("error_code") or "").upper()
    status = str(item.get("status") or result.get("status") or "").lower()
    policy = str(result.get("storage_policy") or detail.get("storage_policy") or "").lower()

    # T21（F-R7-04）：被选中但没执行到的 target（停批/pending/running 中断）。
    # 先于其它判据，避免落到 L0/TOOL 里被误读成站点结论。
    if status in ("pending", "running", "queued"):
        return "NOT_EXECUTED"

    if policy == "p2p_sender_online" or code == "P2P_SENDER_ONLINE":
        return "P2P"
    # T20：挑战页先于 L0/NO_UPLOAD_ENTRY 判——站点挡住了爬虫，不是站点没有上传入口。
    if _challenge_page(item, result):
        return "BLOCKED"
    if code in BLOCKED_CODES:
        return "BLOCKED"
    if code in ENV_CODES or probe.get("env_flaky"):
        return "ENV"
    # 注意：计划阶段「没有上传入口」在批次里也记成 status=blocked，
    # 但那不是站点要求身份/人机/付费（BLOCKED 的定义），只是没识别到入口。
    # 所以先按错误码落 L0，别让 status=blocked 一锅端成 BLOCKED。
    # T14 / T15 / T16：只有**纯净的** NO_UPLOAD_ENTRY 才落 L0；页面上有真实的
    # frame 读不到 / 跨域 SecurityError 时，「没入口」是工具受限的后果，记 TOOL。
    # `CLOSED_SHADOW_ROOT_POSSIBLE` 只是猜测（T16），不抬等级，回到 L0。
    if code in ("NO_UPLOAD_ENTRY", "TOOL_DOM_UNREADABLE"):
        return "TOOL" if _has_dom_unreadable(item, result) else "L0"
    if _hash_matched(result):
        return "L3-D" if batch_mode in ("replay", "replay_upload") else "L3-T"
    if result.get("share_verified") or probe.get("link_state") == "ok":
        return "L2+"
    if code in UPLOADED_CODES or detail.get("uploaded") is True:
        return "L2"
    if code in TOOL_CODES:
        return "TOOL"
    if status == "blocked":
        # 到这一步还没有错误码，只能是执行期/校验期报的阻断（登录模态等）
        return "BLOCKED"
    upload = detail.get("upload") or {}
    if status == "planned":
        return "L1" if int(upload.get("steps") or 0) > 0 else "L0"
    if status in ("succeeded", "downloaded", "ok"):
        return "L2+"
    return "TOOL" if status in ("failed", "page_error") else "L0"


def _sequence(item: dict, result: dict) -> tuple[str, int]:
    detail = item.get("detail") or {}
    upload = detail.get("upload") or detail.get("download") or {}
    sequence = result.get("sequence") or {}
    sequence_id = str(
        upload.get("sequence_id") or detail.get("sequence_id") or sequence.get("sequence_id") or ""
    )
    version = upload.get("version") or detail.get("version") or sequence.get("version") or 0
    try:
        version = int(version)
    except (TypeError, ValueError):
        version = 0
    return sequence_id, version


def build_rows(
    checkpoint: dict,
    records: list[dict],
    exit_ip: str,
    run_dir: Path,
    output_root: Path,
) -> tuple[list[dict], list[str]]:
    batch_mode = str(checkpoint.get("mode") or "")
    try:
        run_rel = run_dir.resolve().relative_to(output_root.resolve()).as_posix()
    except (ValueError, OSError):
        run_rel = run_dir.name
    rows: list[dict] = []
    problems: list[str] = []
    for item in checkpoint.get("items") or []:
        result = _pick_result(item, records)
        sequence_id, version = _sequence(item, result)
        detail = item.get("detail") or {}
        evidence, evidence_missing = _short_evidence(
            result, item, run_dir, run_rel, output_root
        )
        source_row = int(item.get("source_row") or 0)
        if source_row < 2:
            # 没有物理行号就没法换算成台账序号，宁可失败也不写 0 混进汇总
            problems.append(
                f"source_row 缺失或非法：{item.get('domain') or item.get('entry_url')} → {source_row}"
            )
            seq = 0
        else:
            seq = source_row - 1
        rows.append({
            "row": seq,
            "_source_row": source_row,
            "url": str(item.get("entry_url") or ""),
            "level": _derive_level(item, result, batch_mode),
            "sequence_id": sequence_id,
            "version": version,
            "status": str(item.get("status") or result.get("status") or ""),
            "reason": _derive_reason(item, result),
            "evidence": evidence,
            "_evidence_missing": evidence_missing,
            "date": str(result.get("finished_at") or result.get("started_at")
                        or item.get("updated_at") or "")[:10],
            "exit_ip": exit_ip,
            "_domain": str(item.get("domain") or ""),
            "_note": str(detail.get("note") or ""),
            # T21（F-R7-03）：L3-F 的直链取回证据（链接/字节/sha256/日期）。
            # 协议 §3 说「原样保留」；旧实现只留在 checkpoint 里，eval.json 看不到。
            "_direct_fetch": detail.get("direct_fetch") or result.get("direct_fetch") or {},
            # T23（F-R7-13）：人工复核结论要跟着 eval 走。R7 补跑里 5 站按截图/curl
            # 改判过，但 detail.adjudicated 只留在 checkpoint，eval.json 看不到是谁、
            # 依据什么改的。有才写，没有就不写 key。
            "_adjudicated": detail.get("adjudicated") or result.get("adjudicated") or "",
            # T16：猜测型证据单独记，只进 JSON note，不参与 level
            "_shadow_possible": _shadow_possible(item, result),
        })

    # T19（F-T18-01）：L0 / NO_UPLOAD_ENTRY 一律补 `entry_unobserved=true`。
    # 这条 note 的语义是「这次没观察到入口」，不是「站点不支持上传」——放在级别旁边，
    # 避免下游（人或脚本）把 L0 直接读成站点结论。
    for row in rows:
        row["_entry_unobserved"] = (
            row["level"] == "L0" and row["reason"] == "NO_UPLOAD_ENTRY"
        )
    rows.sort(key=lambda r: (r["row"], r["url"]))

    seen: dict[int, str] = {}
    for row in rows:
        if row["row"] in seen:
            problems.append(f"row {row['row']}（序号）重复：{seen[row['row']]} 与 {row['url']}")
        else:
            seen[row["row"]] = row["url"]
    for row in rows:
        if row["level"] not in LEVELS:
            problems.append(f"row {row['row']} level 非法：{row['level']!r}")
        if row["reason"] not in REASONS:
            problems.append(f"row {row['row']} reason 不在枚举内：{row['reason']!r}（先加进 REASONS）")
        # T21（F-R7-03）：L3-F 的定义就是「无 Cookie 直链取回 + 哈希一致」，
        # 没有 direct_fetch 就不许落 L3-F——否则下游无法复核这条结论。
        if row["level"] == "L3-F" and not row["_direct_fetch"]:
            problems.append(
                f"row {row['row']} level=L3-F 但缺少 detail.direct_fetch（链接/字节/sha256/日期）"
            )
    return rows, problems


def write_outputs(rows: list[dict], checkpoint: dict, args, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "eval.csv"
    json_path = out_dir / "eval.json"

    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(COLUMNS)
        for row in rows:
            writer.writerow([row[column] for column in COLUMNS])

    counts: dict[str, int] = {}
    for row in rows:
        counts[row["level"]] = counts.get(row["level"], 0) + 1

    payload = {
        "batch_id": str(checkpoint.get("batch_id") or ""),
        "baseline": args.baseline,
        "head": args.head,
        "started_at": str((checkpoint.get("options") or {}).get("started_at") or ""),
        "finished_at": str(checkpoint.get("updated_at") or ""),
        "exit_ip": args.exit_ip,
        "expect_rows": args.expect_rows,
        "columns": list(COLUMNS),
        "counts": counts,
        "sites": [
            {
                **{column: row[column] for column in COLUMNS},
                # T13c：CSV 的 row 是序号，物理行号留在 JSON 里，方便回查 xlsx
                "source_row": row["_source_row"],
                # T21（F-R7-03）：有直链证据就原样带出（L3-F 必须有，已在 build_rows 断言）
                **({"direct_fetch": row["_direct_fetch"]} if row["_direct_fetch"] else {}),
                # T23（F-R7-13）：人工复核留痕（原样带出，没复核就不写 key）
                **({"adjudicated": row["_adjudicated"]} if row.get("_adjudicated") else {}),
                # T22（F-R7-10）：`detail.note` 以前只写进 checkpoint，eval.json 永远看不到，
                # 结论理由只能回批次文件里翻。现在原样带出，并把三个标记并进同一串；
                # 没有 note 时是空串（字段本身始终存在，下游不用判 key 是否存在）。
                "note": "；".join(
                    part for part in (
                        row.get("_note") or "",
                        "evidence_missing=true" if row.get("_evidence_missing") else "",
                        "shadow_possible=true" if row.get("_shadow_possible") else "",
                        "entry_unobserved=true" if row.get("_entry_unobserved") else "",
                    ) if part
                ),
            }
            for row in rows
        ],
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"csv": csv_path, "json": json_path, "counts": counts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出全量评估结果（eval.csv / eval.json）")
    parser.add_argument("--checkpoint", required=True, help="batch_checkpoint.json")
    parser.add_argument("--run-summary", action="append", default=[], help="run_summary.json / 目录，可多次")
    parser.add_argument("--out-dir", default="", help="输出目录，默认与 checkpoint 同目录")
    parser.add_argument("--expect-rows", type=int, default=156,
                        help="行数断言，0 表示不校验（默认 156；等于 156 时额外断言序号 1..156）")
    parser.add_argument("--baseline", default="B4", help="基线代号（默认 B4）")
    parser.add_argument("--head", default="", help="本批实际 HEAD，默认取 checkpoint.head")
    parser.add_argument("--exit-ip", default="", help="本批出口 IP（写在每行末尾）")
    parser.add_argument("--lenient", action="store_true", help="未知 reason 降级为 EXECUTION_ERROR 而不是失败")
    args = parser.parse_args(argv)

    checkpoint_path = Path(args.checkpoint)
    if not checkpoint_path.is_file():
        print(f"[错误] 找不到 checkpoint: {checkpoint_path}")
        return 4
    checkpoint = _read_json(checkpoint_path)

    args.head = args.head or str(checkpoint.get("head") or "")
    if not args.head:
        print("[警告] 未记录 HEAD：协议 §8 要求每批记录实际 HEAD，请用 --head 补上")

    records = _load_results(args.run_summary)
    run_dir = checkpoint_path.parent
    # runs/<batch>/batch_checkpoint.json → 输出根是 runs 的上一级；
    # 其他布局退化成「批次目录的上一级」，只为把证据压成相对路径。
    output_root = run_dir.parent.parent if run_dir.parent.name == "runs" else run_dir.parent
    rows, problems = build_rows(checkpoint, records, args.exit_ip, run_dir, output_root)

    if args.lenient:
        soft = [p for p in problems if "reason 不在枚举内" in p]
        problems = [p for p in problems if "reason 不在枚举内" not in p]
        for row in rows:
            if row["reason"] not in REASONS:
                row["reason"] = "EXECUTION_ERROR"
        for item in soft:
            print(f"[警告] {item}（已降级为 EXECUTION_ERROR）")

    if problems:
        for problem in problems:
            print(f"[错误] {problem}")
        print(f"[失败] 校验未通过，未写入任何文件（{len(problems)} 项）")
        return 2

    if args.expect_rows and len(rows) != args.expect_rows:
        print(f"[失败] 行数断言失败：期望 {args.expect_rows}，实际 {len(rows)}")
        return 3

    # T13c：全量模式（156 行）额外断言序号是 1..156 连续——行数对但序号错位，
    # 恰恰是切片/重编号最容易留到下游的问题，光看行数发现不了。
    if args.expect_rows == FULL_ROWS:
        seqs = [row["row"] for row in rows]
        if seqs != list(range(1, FULL_ROWS + 1)):
            missing = sorted(set(range(1, FULL_ROWS + 1)) - set(seqs))
            duplicated = sorted({s for s in seqs if seqs.count(s) > 1})
            print(f"[失败] 全量序号断言失败：应为 1..{FULL_ROWS}；"
                  f"缺号 {missing[:10]}；重复 {duplicated[:10]}")
            return 3

    out_dir = Path(args.out_dir) if args.out_dir else checkpoint_path.parent
    written = write_outputs(rows, checkpoint, args, out_dir)
    print(f"[完成] {len(rows)} 行 → {written['csv']}")
    missing = sum(1 for row in rows if row.get("_evidence_missing"))
    print(f"[完成] 批次 {checkpoint.get('batch_id', '')} head={args.head or '<未记录>'} "
          f"counts={json.dumps(written['counts'], ensure_ascii=False)} "
          f"evidence_missing={missing}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

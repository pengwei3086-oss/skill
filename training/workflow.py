"""Isolated acceptance, local demo and bounded invocation workflow.

python -m training.workflow --help
Stdlib runner; artifact summaries never imply that failed checks passed.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.metadata
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
# T07：原七组自测（89 项）+ T01–T05 正反例（42 项）全部进默认门禁。
SUITES = ("browser", "planner", "executor", "downloader", "replay", "batch", "stats",
          "t01", "t02", "t03", "t04", "t05", "t06", "t08", "t09", "t10", "t11", "t13",
          "t13c", "t14", "t15", "t16", "t17", "t18", "t19", "t20", "t21", "t22", "t23",
          "sequence_package")
#: 对外发布分母。增删测试时同步更新这里的数字和 README；不匹配只报“分母不一致”，
#: 不会把失败改写成通过。
EXPECTED_TOTALS = {"tests": 293, "contracts": 12, "workflow_tests": 6}

_RAN_RE = re.compile(r"Ran (\d+) tests? in ")
_RESULT_RE = re.compile(r"结果\]?\s*[:：]?\s*(\d+)/(\d+)\s*通过")


def test_counts(content: str) -> dict:
    """从 check_*.py 的结果行（``[结果] X/Y 通过`` 或 ``结果: X/Y 通过``）取计数。

    旧套件没有结果行时退回统计 ``[PASS]`` 行数；unittest 用 ``Ran N tests``。
    """
    passed, total = 0, 0
    match = _RESULT_RE.search(content)
    if match:
        passed, total = int(match.group(1)), int(match.group(2))
    elif "[PASS]" in content or "[FAIL]" in content:
        # 没有结果行时，分母必须是 PASS+FAIL：只数 PASS 会在有失败时低估总数（T06 顺手项）。
        passed = content.count("[PASS]")
        total = passed + content.count("[FAIL]")
    else:
        match = _RAN_RE.search(content)
        if match:
            total = int(match.group(1))
            passed = total if re.search(r"^OK$", content, re.MULTILINE) else 0
    return {"passed": passed, "total": total}


def fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot_database(source: Path, destination: Path) -> dict:
    """SQLite backup includes committed WAL data; never initializes the source."""
    if not source.is_file():
        raise ValueError(f"Database not found: {source}")
    if source.resolve() == destination.resolve():
        raise ValueError("Snapshot destination must differ from source")
    destination.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return {"source": str(source), "snapshot": str(destination),
            "source_sha256": fingerprint(source), "snapshot_sha256": fingerprint(destination)}


def audit_database(path: Path) -> dict:
    """Read-only audit, independent of verify_all's truthiness/status bug."""
    from training.models import OperationSequence, SCHEMA_VERSION
    if not path.is_file():
        raise ValueError(f"Database not found: {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    result = {"path": str(path), "issues": [], "services": [], "ready_services": [], "sequence_count": 0}
    try:
        integrity = [r[0] for r in conn.execute("PRAGMA integrity_check")]
        result["integrity"] = integrity
        if integrity != ["ok"]:
            result["issues"].append("SQLite integrity check failed")
        result["foreign_key_violations"] = [list(r) for r in conn.execute("PRAGMA foreign_key_check")]
        if result["foreign_key_violations"]:
            result["issues"].append("Foreign key violations")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"services", "sequences", "runs", "artifacts", "observations", "batches", "batch_items", "schema_meta"}
        missing = sorted(required - tables)
        if missing:
            result["issues"].append(f"Missing tables: {', '.join(missing)}")
            return result
        meta = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        if not meta or meta[0] != str(SCHEMA_VERSION):
            result["issues"].append("Unsupported database schema version")
        services = [dict(r) for r in conn.execute("SELECT service_id,entry_url,domain FROM services ORDER BY entry_url")]
        result["services"] = services
        current = {}
        for row in conn.execute("SELECT * FROM sequences"):
            result["sequence_count"] += 1
            row = dict(row)
            issues = []
            try:
                data = json.loads(row["steps_json"])
                seq = OperationSequence.from_dict(data)
                issues.extend(seq.problems())
                if int(row["schema_version"]) != SCHEMA_VERSION or seq.schema_version != SCHEMA_VERSION:
                    issues.append("Unsupported sequence schema_version")
                if seq.seq_type != row["seq_type"] or seq.status != row["status"]:
                    # Store writes status in SQL and refreshes it when loading: SQL is authoritative.
                    if seq.seq_type != row["seq_type"]:
                        issues.append("Sequence type differs from SQL row")
                for step in seq.steps:
                    if step.action == "download" and step.params.get("save_to", "DOWNLOAD_DIR") not in ("", "DOWNLOAD_DIR"):
                        issues.append("Download save_to escapes DOWNLOAD_DIR contract")
            except Exception as exc:
                issues.append(f"Invalid sequence JSON: {type(exc).__name__}")
            if issues:
                result["issues"].append({"sequence_id": row["sequence_id"], "problems": issues})
            if row["is_current"] and row["status"] == "verified" and not issues:
                current.setdefault(row["service_id"], set()).add(row["seq_type"])
        result["ready_services"] = [s for s in services if current.get(s["service_id"]) == {"upload", "download"}]
        result["run_counts"] = [dict(r) for r in conn.execute("SELECT mode,status,COUNT(*) AS count FROM runs GROUP BY mode,status")]
        return result
    finally:
        conn.close()


def run_command(name: str, command: list[str], directory: Path, timeout: float) -> dict:
    started = time.monotonic()
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env.pop("LLM_API_KEY", None)  # This workflow uses rules; acceptance must not incur model calls.
    log_path = directory / f"{name}.log"
    with log_path.open("w", encoding="utf-8") as log:
        try:
            proc = subprocess.Popen(command, cwd=PROJECT, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                # On Windows stop the child tree too, including Chromium and CLI grandchildren.
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
                else:
                    proc.kill()
                proc.wait()
                code = 124
        except OSError as exc:
            log.write(f"{type(exc).__name__}: {exc}\n")
            code = 3
    content = log_path.read_text(encoding="utf-8", errors="replace")
    counts = test_counts(content)
    return {"name": name, "command": command, "exit_code": code,
            "status": "passed" if code == 0 else "failed", "seconds": round(time.monotonic() - started, 2),
            "log": str(log_path), "pass_lines": content.count("[PASS]"),
            "failure_lines": content.count("[FAIL]"),
            "tests_passed": counts["passed"], "tests_total": counts["total"],
            "tail": content.splitlines()[-5:]}


def local_demo(directory: Path) -> dict:
    """Train and call the standalone verifier against a real loopback HTTP fixture."""
    from training import store, verify_all
    from training.browser import SessionManager
    from training.config import CONFIG, set_output_dir
    from training.executor import train_download, train_upload
    from training.tests.upload_server import FixtureServer
    from openpyxl import Workbook
    state = directory / "state"
    original = dict(CONFIG)
    set_output_dir(state)
    CONFIG["llm_enabled"] = False
    try:
        store.init_db()
        with FixtureServer() as server:
            service = {"url": server.base_url + "/auto.html", "domain": "auto.test"}
            with SessionManager() as manager:
                up = train_upload(service, store=store, manager=manager, run_dir=directory / "train",
                                  output_dir=state, link_timeout_ms=8000)
                if up.get("status") != "succeeded":
                    raise ValueError("Local upload training failed: " + str(up.get("error_code")))
                art = store.get_artifact(up["artifact_id"])
                down = train_download(service, art, store=store, manager=manager, run_dir=directory / "train",
                                      output_dir=state, timeout_ms=15000)
                if down.get("status") != "succeeded":
                    raise ValueError("Local download training failed: " + str(down.get("error_code")))
            book = Workbook()
            book.active.append(["域名", "URL", "IP", "国家"])
            book.active.append(["auto.test", service["url"], "127.0.0.1", "local fixture"])
            input_path = directory / "local-input.xlsx"
            book.save(input_path)
            snapshot_database(state / "training.db", directory / "verify-state" / "training.db")
            code = verify_all.main(["--input", str(input_path), "--db", str(directory / "verify-state" / "training.db"),
                                    "--output-dir", str(directory / "verify"), "--limit", "1",
                                    "--link-timeout", "8", "--download-timeout", "15"])
            report_file = next((directory / "verify").glob("*/report.json"))
            report = json.loads(report_file.read_text(encoding="utf-8"))
            counts = report["totals"]["counts"]
            passed = code == 0 and counts["passed"] == counts["executed"] == 1 and counts["failed"] == 0
            return {"name": "local-demo", "status": "passed" if passed else "failed", "exit_code": 0 if passed else 7,
                    "scope": "loopback only; ephemeral service URL expires after demo", "counts": counts,
                    "training": {"upload": up["status"], "download": down["status"]}, "report": str(report_file)}
    finally:
        CONFIG.clear()
        CONFIG.update(original)


def _selected_input(path: Path, targets: list[str], destination: Path) -> list[dict]:
    """Never use domain fallback across distinct path/query entrypoints."""
    from training.loader import load_services, normalize_url
    from openpyxl import Workbook
    services = load_services(str(path)).services
    chosen = []
    for target in targets:
        normalized, _ = normalize_url(target)
        exact = [s for s in services if s["url"] == normalized]
        matches = exact or [s for s in services if target.lower() in {s["domain"].lower(), s["host"].lower()}]
        if len(matches) != 1:
            raise ValueError(f"Target must match exactly one input entry: {target} (matched {len(matches)})")
        if matches[0] not in chosen:
            chosen.append(matches[0])
    book = Workbook()
    book.active.append(["域名", "URL", "IP", "国家"])
    for row in chosen:
        book.active.append([row["domain"], row["url"], row.get("ip", ""), row.get("country", "")])
    book.save(destination)
    return chosen


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("acceptance", "local-demo", "verify", "train", "replay", "batch"), default="acceptance")
    parser.add_argument("--db", type=Path, help="Source database; always read-only/snapshotted")
    parser.add_argument("--input", type=Path, default=PROJECT / "网址筛查_可用清单结果.xlsx")
    parser.add_argument("--only", help="Explicit comma-separated URLs or unambiguous domains; required for public network modes")
    parser.add_argument("--output-dir", type=Path, default=PROJECT / "training/output/workflow")
    parser.add_argument("--suites", default=",".join(SUITES), help="Comma-separated existing selftest groups, or none")
    parser.add_argument("--timeout", type=float, default=300, help="Timeout for each child command")
    parser.add_argument("--repeat", type=int, default=1, help="Verification attempts per selected URL")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)
    if args.timeout <= 0 or args.repeat < 1:
        parser.error("timeout must be positive; repeat must be at least 1")
    suites = [] if args.suites == "none" else [s.strip() for s in args.suites.split(",") if s.strip()]
    if set(suites) - set(SUITES):
        parser.error("Unknown selftest suite")
    if args.mode in ("verify", "train", "replay", "batch") and not args.only:
        parser.error("Public network modes require --only to specify bounded scope")
    if args.mode in ("verify", "replay") and not args.db:
        parser.error("verify/replay require --db")
    directory = args.output_dir.resolve() / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8])
    directory.mkdir(parents=True)
    summary = {"schema": "training-workflow/1", "generated_at": datetime.now(timezone.utc).isoformat(),
               "mode": args.mode, "project_root": str(PROJECT), "python": sys.executable,
               "python_version": sys.version, "environment": {}, "stages": [], "limitations": [],
               "output_dir": str(directory), "product_release_approved": False}
    exit_code = 0
    try:
        for name in ("playwright", "openpyxl"):
            try:
                summary["environment"][name] = importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                summary["environment"][name] = "missing"
        if args.mode == "acceptance":
            for suite in suites:
                stage = run_command(f"check_{suite}", [sys.executable, "-m", f"training.tests.check_{suite}"], directory, args.timeout)
                summary["stages"].append(stage)
            summary["stages"].append(run_command("contracts", [sys.executable, "-m", "unittest", "training.tests.check_acceptance", "-v"], directory, args.timeout))
            summary["stages"].append(run_command("workflow-tests", [sys.executable, "-m", "unittest", "training.tests.check_workflow", "-v"], directory, args.timeout))
            if args.db:
                audit = audit_database(args.db.resolve())
                (directory / "database-audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
                summary["stages"].append({"name": "database-audit", "status": "failed" if audit["issues"] else "passed",
                                          "issues": audit["issues"], "ready_services": len(audit["ready_services"])})
            if len(suites) != len(SUITES) or set(suites) != set(SUITES):
                summary["limitations"].append("Partial selftest selection; this is not a complete acceptance run")
            # 先记录真实计数，再核对发布分母；不一致只降级为“未批准发布”，不改写阶段结论。
            actual = {"tests": 0, "contracts": 0, "workflow_tests": 0}
            for stage in summary["stages"]:
                name = stage["name"]
                if name == "contracts":
                    actual["contracts"] = stage.get("tests_total", 0)
                elif name == "workflow-tests":
                    actual["workflow_tests"] = stage.get("tests_total", 0)
                elif name.startswith("check_"):
                    actual["tests"] += stage.get("tests_total", 0)
            summary["test_totals"] = {
                key: {"actual": actual[key], "expected": EXPECTED_TOTALS[key],
                      "match": actual[key] == EXPECTED_TOTALS[key]}
                for key in EXPECTED_TOTALS
            }
            if set(suites) == set(SUITES):
                mismatch = [f"{k} {v['actual']}/{v['expected']}"
                            for k, v in summary["test_totals"].items() if not v["match"]]
                if mismatch:
                    summary["limitations"].append(
                        "Test denominator mismatch (actual/expected): " + ", ".join(mismatch)
                        + "; update EXPECTED_TOTALS and the docs together")
        elif args.mode == "local-demo":
            with (directory / "local-demo.log").open("w", encoding="utf-8") as log, contextlib.redirect_stdout(log):
                summary["stages"].append(local_demo(directory))
            summary["limitations"].append("Local fixture proves integration, not public site availability")
        else:
            targets = [x.strip() for x in args.only.split(",") if x.strip()]
            if not targets:
                raise ValueError("--only must contain a target")
            chosen = _selected_input(args.input.resolve(), targets, directory / "selected-input.xlsx")
            summary["selection"] = [{"url": s["url"], "source_row": s["source_row"]} for s in chosen]
            state = directory / "state"
            if args.db:
                summary["database"] = snapshot_database(args.db.resolve(), state / "training.db")
            if args.mode in ("verify", "replay"):
                audit = audit_database(state / "training.db")
                (directory / "database-audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
                ready = {s["entry_url"] for s in audit["ready_services"]}
                if audit["issues"] or any(s["url"] not in ready for s in chosen):
                    raise ValueError("Exact entrypoints lack verified, valid, supported sequences; see database-audit.json")
            if args.mode == "verify":
                command = [sys.executable, "-m", "training.verify_all", "--input", str(directory / "selected-input.xlsx"),
                           "--db", str(state / "training.db"), "--output-dir", str(directory / "verify"),
                           "--repeat", str(args.repeat), "--seed", str(args.seed), "--nav-timeout", "30",
                           "--link-timeout", "35", "--download-timeout", "60"]
                stage = run_command("verify", command, directory, args.timeout)
                if stage.get("exit_code") == 8:
                    # T03/F07：未充分测试（无执行/无通过/阻塞）与失败分开表达
                    stage["status"] = "incomplete"
                summary["stages"].append(stage)
                reports = list((directory / "verify").glob("*/report.json"))
                if reports:
                    report = json.loads(reports[-1].read_text(encoding="utf-8"))
                    counts = report["totals"]["counts"]
                    summary["verification"] = {"report": str(reports[-1]), "counts": counts,
                                               "unique_urls_executed": len({c["url"] for c in report["cases"] if c["status"] in ("passed", "failed")}),
                                               "selected_urls": len(chosen)}
                    if counts["executed"] == 0 or counts["skipped"] or counts["failed"]:
                        stage["status"] = "failed"
                else:
                    stage["status"] = "failed"
            else:
                if args.mode == "replay" and len(chosen) != 1:
                    raise ValueError("replay requires one exact target; use verify for multiple")
                command = [sys.executable, "-m", "training.train", "--mode", "replay" if args.mode == "replay" else "full",
                           "--input", str(directory / "selected-input.xlsx"), "--output-dir", str(state),
                           "--nav-timeout", "30", "--link-timeout", "35", "--download-timeout", "60", "--delay", "1"]
                if args.mode == "batch":
                    command += ["--batch", "--limit", str(len(chosen)), "--concurrency", "1", "--retry", "0"]
                elif args.mode == "replay":
                    command += ["--url", chosen[0]["url"]]
                else:
                    command += ["--limit", str(len(chosen))]
                summary["stages"].append(run_command(args.mode, command, directory, args.timeout))
            if args.db:
                summary["database"]["source_sha256_after"] = fingerprint(args.db.resolve())
                summary["database"]["source_unchanged"] = summary["database"]["source_sha256_after"] == summary["database"]["source_sha256"]
                if not summary["database"]["source_unchanged"]:
                    summary["limitations"].append("Source file changed during run; check concurrent writers")
                    exit_code = 7
            summary["limitations"].append("Operation result is not a complete code acceptance/release approval")
        gate_incomplete = any(
            x.startswith("Partial selftest selection")
            or x.startswith("Test denominator mismatch")
            for x in summary["limitations"]
        )
        if any(s["status"] == "failed" for s in summary["stages"]):
            exit_code = 7
        elif gate_incomplete or any(s["status"] == "incomplete" for s in summary["stages"]):
            # 裁剪自测 / 分母不符与“未充分测试”同义：不能返回 0（T07 验收发现的口径缺口）。
            exit_code = 8
    except Exception as exc:
        summary["error"] = {"type": type(exc).__name__, "message": str(exc)}
        exit_code = 3
    if exit_code == 0:
        summary["status"] = "passed"
    elif exit_code == 8:
        summary["status"] = "incomplete"
    else:
        summary["status"] = "failed"
    summary["exit_code"] = exit_code
    summary["product_release_approved"] = bool(args.mode == "acceptance" and exit_code == 0 and not summary["limitations"])
    (directory / "workflow.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# Training workflow result", "", f"Mode: {args.mode}", f"Status: {summary['status']} (exit {exit_code})",
             f"Product release approved: {summary['product_release_approved']}", "", "| Stage | Status | Evidence |", "| --- | --- | --- |"]
    for stage in summary["stages"]:
        lines.append(f"| {stage['name']} | {stage['status']} | {stage.get('log') or stage.get('report') or 'workflow.json'} |")
    if summary.get("test_totals"):
        lines += ["", "| Denominator | Actual | Expected |", "| --- | --- | --- |"]
        for key, value in summary["test_totals"].items():
            lines.append(f"| {key} | {value['actual']} | {value['expected']} |")
    lines += ["", "Limitations:"] + [f"- {x}" for x in summary["limitations"]]
    if summary.get("error"):
        lines += ["", "Error: " + summary["error"]["message"]]
    (directory / "workflow.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"status": summary["status"], "exit_code": exit_code, "summary": str(directory / "workflow.json")}, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

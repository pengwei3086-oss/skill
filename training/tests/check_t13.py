"""T13 回归：评估结果导出（scripts/export_eval.py）。

覆盖三件容易出错的事：

1. **格式**：CSV 固定列序、UTF-8 **无 BOM**、一行一站；JSON 结构按协议 §7；
2. **枚举与行数**：reason 必须在内置枚举里（未知码直接失败，不乱猜），
   行数默认断言 156（全量台账），可用 `--expect-rows` 覆盖；
3. **level 推导**：显式值优先，其余按协议 §3 的判据从 checkpoint + run_summary
   推出来（含 L3-T / L3-D 的 replay 区分、L3-F 只能显式给）；
4. **证据路径三级回退**（T13b）：run_summary → `plans/<domain>_upload_v1.json` →
   批次目录；都取不到留空并在 JSON `note` 里标 `evidence_missing=true`；
   任何情况下都只能是相对路径；
5. **probe_error 拆分**（T13b）：`selector_stability.unstable` 里 `after == -1`
   的记录不算不稳定，单独进 `probe_error`；
6. **row = 台账序号**（T13c）：CSV 的 `row` 是 `source_row - 1`（xlsx 第 1 行是表头），
   JSON 里同时留 `source_row`；全量 156 行时额外断言序号连续 1..156。

全部本地：临时目录里造样例 json，子进程调用导出脚本，不联网、不读生产数据。

运行：python -m training.tests.check_t13
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training.tests.check_t11 import check, RESULTS  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "export_eval.py"
HEAD = "8baf2bafae7fe7759556347f1e64584d5f119232069ab18576f8873ed3eca292"
COLUMNS = ["row", "url", "level", "sequence_id", "version",
           "status", "reason", "evidence", "date", "exit_ip"]


def _run(args: list[str]) -> tuple[int, str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=120,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _item(row: int, domain: str, status: str, code: str = "", **detail) -> dict:
    return {
        "source_row": row, "entry_url": f"https://{domain}", "domain": domain,
        "service_id": f"srv_{domain.split('.')[0]}", "status": status,
        "error_code": code or None, "error": "", "detail": detail,
        "updated_at": "2026-12-08T10:00:00",
    }


def _write_sample(root: Path, items: list[dict], results: list[dict] | None = None,
                  mode: str = "full", batch_id: str = "batch_t13_ok") -> tuple[Path, list[str]]:
    checkpoint = {
        "batch_id": batch_id, "head": HEAD, "mode": mode, "status": "partial",
        "updated_at": "2026-12-08T10:00:00",
        "options": {"started_at": "2026-12-08T09:30:00"},
        "counts": {}, "items": items,
    }
    path = root / "batch_checkpoint.json"
    path.write_text(json.dumps(checkpoint, ensure_ascii=False, indent=2), encoding="utf-8")
    summaries: list[str] = []
    if results is not None:
        run_dir = root / "runs" / "20261208-100000-t13"
        run_dir.mkdir(parents=True, exist_ok=True)
        summary = {
            "schema": "training_run_summary/step6", "mode": mode,
            "batch_run_id": "20261208-100000-t13",
            "started_at": "2026-12-08T09:30:00", "finished_at": "2026-12-08T10:00:00",
            "counts": {}, "results": results,
        }
        file = run_dir / "run_summary.json"
        file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        summaries.append(str(run_dir))
    return path, summaries


def _read_csv(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def case_basic_export() -> str:
    with tempfile.TemporaryDirectory(prefix="t13-basic-") as tmp:
        root = Path(tmp)
        items = [
            _item(2, "a.test", "downloaded",
                  upload={"steps": 4, "version": 2, "sequence_id": "seq_a"}),
            _item(3, "b.test", "planned", upload={"steps": 5, "version": 1}),
        ]
        results = [
            {"service_id": "srv_a", "url": "https://a.test", "domain": "a.test",
             "status": "downloaded", "share_verified": True,
             "sha256_original": "a" * 64, "download_sha256": "a" * 64,
             "sequence": {"sequence_id": "seq_run", "version": 2},
             "evidence_dir": "E:/priv/runs/20261208-100000-t13/evidence/a.test",
             "started_at": "2026-12-08T09:40:00", "finished_at": "2026-12-08T09:41:00"},
        ]
        checkpoint, summaries = _write_sample(root, items, results)
        out = root / "out"
        code, log = _run(["--checkpoint", str(checkpoint), "--run-summary", summaries[0],
                          "--out-dir", str(out), "--expect-rows", "2",
                          "--exit-ip", "2400:6000:281:3f66::1"])
        assert code == 0, log
        raw = (out / "eval.csv").read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), "CSV 带了 BOM"
        assert raw.startswith(b"row,url,level,", ), raw[:40]
        lines = _read_csv(out / "eval.csv")
        assert lines[0].split(",") == COLUMNS, lines[0]
        assert len(lines) == 3, len(lines)
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        assert payload["batch_id"] == "batch_t13_ok", payload["batch_id"]
        assert payload["head"] == HEAD, payload["head"]
        assert payload["columns"] == COLUMNS, payload["columns"]
        assert len(payload["sites"]) == 2, len(payload["sites"])
        assert payload["sites"][0]["level"] == "L3-T", payload["sites"][0]
        assert payload["sites"][0]["sequence_id"] == "seq_a", payload["sites"][0]
        assert payload["sites"][0]["version"] == 2, payload["sites"][0]
        assert payload["sites"][0]["evidence"].startswith("runs/"), payload["sites"][0]
        assert payload["sites"][0]["exit_ip"] == "2400:6000:281:3f66::1"
        # T13c：CSV 的 row 是序号（source_row - 1），JSON 两列都留
        assert [site["row"] for site in payload["sites"]] == [1, 2], payload["sites"]
        assert [site["source_row"] for site in payload["sites"]] == [2, 3], payload["sites"]
        first_row = lines[1].split(",")
        assert first_row[0] == "1", lines[1]
        return f"CSV {len(lines) - 1} 行、无 BOM、列序正确；row=序号(1,2)、JSON 留 source_row；head={HEAD[:7]}"


def case_level_matrix() -> str:
    with tempfile.TemporaryDirectory(prefix="t13-level-") as tmp:
        root = Path(tmp)
        items = [
            _item(2, "t3t.test", "downloaded"),
            _item(3, "l2p.test", "succeeded"),
            _item(4, "l2.test", "failed", "SHARE_LINK_NOT_VERIFIED"),
            _item(5, "blocked.test", "blocked", "AUTH_REQUIRED"),
            _item(6, "env.test", "failed", "ENV_FLAKY", share_probe={"env_flaky": True}),
            _item(7, "p2p.test", "failed", "SHARE_LINK_NOT_VERIFIED"),
            _item(8, "tool.test", "failed", "LOCATOR_NOT_FOUND"),
            _item(9, "none.test", "failed", "NO_UPLOAD_ENTRY"),
            _item(10, "plan.test", "planned", upload={"steps": 4, "version": 1}),
            # 计划期「没识别到入口」在批次里也记 status=blocked，但这不是站点阻断
            _item(12, "noentry.test", "blocked", "NO_UPLOAD_ENTRY"),
            _item(11, "fetch.test", "succeeded", level="L3-F",
                  direct_fetch={"url": "https://fetch.test/file/x.txt", "bytes": 2048,
                                "sha256": "b" * 64}),
        ]
        results = [
            {"service_id": "srv_t3t", "url": "https://t3t.test", "domain": "t3t.test",
             "status": "downloaded", "share_verified": True,
             "sha256_original": "a" * 64, "download_sha256": "a" * 64},
            {"service_id": "srv_l2p", "url": "https://l2p.test", "domain": "l2p.test",
             "status": "succeeded", "share_verified": True},
            {"service_id": "srv_p2p", "url": "https://p2p.test", "domain": "p2p.test",
             "status": "failed", "storage_policy": "p2p_sender_online"},
            {"service_id": "srv_fetch", "url": "https://fetch.test", "domain": "fetch.test",
             "status": "succeeded", "share_verified": True},
        ]
        checkpoint, summaries = _write_sample(root, items, results)
        code, log = _run(["--checkpoint", str(checkpoint), "--run-summary", summaries[0],
                          "--out-dir", str(root / "out"), "--expect-rows", "11"])
        assert code == 0, log
        payload = json.loads((root / "out" / "eval.json").read_text(encoding="utf-8"))
        levels = {site["url"]: site["level"] for site in payload["sites"]}
        expected = {
            "https://t3t.test": "L3-T",
            "https://l2p.test": "L2+",
            "https://l2.test": "L2",
            "https://blocked.test": "BLOCKED",
            "https://env.test": "ENV",
            "https://p2p.test": "P2P",
            "https://tool.test": "TOOL",
            "https://none.test": "L0",
            "https://plan.test": "L1",
            "https://fetch.test": "L3-F",
            "https://noentry.test": "L0",
        }
        for url, want in expected.items():
            assert levels[url] == want, f"{url}: 期望 {want}，实际 {levels[url]}"
        return "11 种落位全部按判据（含 L3-F 显式值优先、plan 期 no_upload_entry 不算 BLOCKED）"


def case_replay_is_l3d() -> str:
    with tempfile.TemporaryDirectory(prefix="t13-replay-") as tmp:
        root = Path(tmp)
        items = [_item(2, "rep.test", "downloaded")]
        results = [
            {"service_id": "srv_rep", "url": "https://rep.test", "domain": "rep.test",
             "status": "downloaded", "share_verified": True,
             "sha256_original": "c" * 64, "download_sha256": "c" * 64},
        ]
        checkpoint, summaries = _write_sample(root, items, results, mode="replay",
                                             batch_id="batch_t13_replay")
        code, log = _run(["--checkpoint", str(checkpoint), "--run-summary", summaries[0],
                          "--out-dir", str(root / "out"), "--expect-rows", "1"])
        assert code == 0, log
        payload = json.loads((root / "out" / "eval.json").read_text(encoding="utf-8"))
        assert payload["sites"][0]["level"] == "L3-D", payload["sites"][0]
        return "replay 批次的哈希一致记 L3-D（不是 L3-T）"


def case_unknown_reason_fails() -> str:
    with tempfile.TemporaryDirectory(prefix="t13-reason-") as tmp:
        root = Path(tmp)
        checkpoint, _ = _write_sample(
            root, [_item(2, "weird.test", "failed", "MYSTERY_CODE")], None)
        out = root / "out"
        code, log = _run(["--checkpoint", str(checkpoint), "--out-dir", str(out),
                          "--expect-rows", "1"])
        assert code == 2, (code, log)
        assert "MYSTERY_CODE" in log, log
        assert not (out / "eval.csv").exists(), "校验失败却写了 CSV"
        return "未知错误码 → exit 2，且不落盘"


def case_row_count_assertion() -> str:
    with tempfile.TemporaryDirectory(prefix="t13-rows-") as tmp:
        root = Path(tmp)
        checkpoint, _ = _write_sample(root, [_item(2, "one.test", "planned")], None)
        out = root / "out"
        code, log = _run(["--checkpoint", str(checkpoint), "--out-dir", str(out)])
        assert code == 3, (code, log)
        assert "156" in log and "1" in log, log
        assert not (out / "eval.csv").exists(), "行数不符却写了 CSV"
        return "默认期望 156 行，实际 1 行 → exit 3，不落盘"


def case_duplicate_rows() -> str:
    with tempfile.TemporaryDirectory(prefix="t13-dup-") as tmp:
        root = Path(tmp)
        checkpoint, _ = _write_sample(
            root, [_item(2, "dup.test", "planned"), _item(2, "dup2.test", "planned")], None)
        code, log = _run(["--checkpoint", str(checkpoint),
                          "--out-dir", str(root / "out"), "--expect-rows", "2"])
        assert code == 2, (code, log)
        assert "重复" in log, log
        return "同一 source_row 出现两次 → exit 2"


def case_lenient_downgrade() -> str:
    with tempfile.TemporaryDirectory(prefix="t13-lenient-") as tmp:
        root = Path(tmp)
        checkpoint, _ = _write_sample(
            root, [_item(2, "weird.test", "failed", "MYSTERY_CODE")], None)
        out = root / "out"
        code, log = _run(["--checkpoint", str(checkpoint), "--out-dir", str(out),
                          "--expect-rows", "1", "--lenient"])
        assert code == 0, (code, log)
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        assert payload["sites"][0]["reason"] == "EXECUTION_ERROR", payload["sites"][0]
        return "--lenient 把未知码降级为 EXECUTION_ERROR 并照常导出"


def case_head_recorded() -> str:
    with tempfile.TemporaryDirectory(prefix="t13-head-") as tmp:
        root = Path(tmp)
        checkpoint, _ = _write_sample(root, [_item(2, "h.test", "planned")], None)
        code, log = _run(["--checkpoint", str(checkpoint), "--out-dir", str(root / "out"),
                          "--expect-rows", "1", "--head", "deadbeef"])
        assert code == 0, log
        payload = json.loads((root / "out" / "eval.json").read_text(encoding="utf-8"))
        assert payload["head"] == "deadbeef", payload["head"]
        assert payload["baseline"] == "B4", payload["baseline"]
        return "--head 覆盖 checkpoint 里的值并写进 eval.json"


def _write_nested(root: Path, items: list[dict]) -> tuple[Path, Path]:
    """把 checkpoint 写到 <root>/runs/<id>/ 下，模拟真实批次目录。"""
    run_dir = root / "runs" / "20261208-150000-t13b"
    run_dir.mkdir(parents=True, exist_ok=True)
    checkpoint = {
        "batch_id": "batch_t13b", "head": HEAD, "mode": "plan", "status": "partial",
        "updated_at": "2026-12-08T15:00:00", "options": {"started_at": "2026-12-08T14:59:00"},
        "counts": {}, "items": items,
    }
    path = run_dir / "batch_checkpoint.json"
    path.write_text(json.dumps(checkpoint, ensure_ascii=False, indent=2), encoding="utf-8")
    return run_dir, path


def case_evidence_plan_fallback() -> str:
    with tempfile.TemporaryDirectory(prefix="t13b-plan-") as tmp:
        root = Path(tmp)
        run_dir, checkpoint = _write_nested(
            root, [_item(2, "planonly.test", "planned", upload={"steps": 4, "version": 1})])
        plans = run_dir / "plans"
        plans.mkdir()
        (plans / "planonly.test_upload_v1.json").write_text("{}", encoding="utf-8")
        out = root / "out"
        code, log = _run(["--checkpoint", str(checkpoint), "--out-dir", str(out),
                          "--expect-rows", "1", "--head", "bd13fa4"])
        assert code == 0, log
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        evidence = payload["sites"][0]["evidence"]
        assert evidence == "runs/20261208-150000-t13b/plans/planonly.test_upload_v1.json", evidence
        assert not Path(evidence).is_absolute(), evidence
        return f"无 run_summary 时回退到计划文件：{evidence}"


def case_evidence_batch_fallback() -> str:
    with tempfile.TemporaryDirectory(prefix="t13b-batch-") as tmp:
        root = Path(tmp)
        run_dir, checkpoint = _write_nested(root, [_item(3, "noentry.test", "blocked", "NO_UPLOAD_ENTRY")])
        (run_dir / "batch.jsonl").write_text("{}\n", encoding="utf-8")
        out = root / "out"
        code, log = _run(["--checkpoint", str(checkpoint), "--out-dir", str(out),
                          "--expect-rows", "1", "--head", "bd13fa4"])
        assert code == 0, log
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        evidence = payload["sites"][0]["evidence"]
        assert evidence == "runs/20261208-150000-t13b", evidence
        # T19（F-T18-01）：L0 / NO_UPLOAD_ENTRY 的 note 统一补 `entry_unobserved=true`。
        # 这条用例本来断言 note 为空；口径变了，断言跟着变（不是放宽：仍是精确匹配）。
        assert payload["sites"][0]["note"] == "entry_unobserved=true", payload["sites"][0]
        return f"无计划文件时回退到批次目录：{evidence}（note 带 entry_unobserved）"


def case_evidence_missing() -> str:
    with tempfile.TemporaryDirectory(prefix="t13b-miss-") as tmp:
        root = Path(tmp)
        bare = root / "bare"
        bare.mkdir()
        checkpoint = bare / "batch_checkpoint.json"
        checkpoint.write_text(json.dumps({
            "batch_id": "batch_t13b_bare", "head": HEAD, "mode": "plan",
            "updated_at": "2026-12-08T15:00:00", "items": [_item(4, "bare.test", "planned")],
        }, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        code, log = _run(["--checkpoint", str(checkpoint), "--out-dir", str(out),
                          "--expect-rows", "1", "--head", "bd13fa4"])
        assert code == 0, log
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        site = payload["sites"][0]
        assert site["evidence"] == "", site
        assert site["note"] == "evidence_missing=true", site
        return "三级都取不到 → evidence 留空、JSON note 标 evidence_missing=true"


def case_probe_error_split() -> str:
    from training.analyzer import PlanOutcome, planning_evidence

    outcome = PlanOutcome()
    outcome.details = {
        "selector_stability": {
            "reloaded": True, "checked": 3, "unique_now": 3,
            "unstable": [
                {"step": 3, "selector": "#real-gone", "before": 1, "after": 0},
                {"step": 4, "selector": "#start_upload_btn", "before": 1, "after": -1},
            ],
            "probe_error": [
                {"step": 5, "selector": "#other", "before": 1, "after": -1, "probe_error": True},
            ],
        }
    }
    stability = planning_evidence(outcome)["selector_stability"]
    unstable = stability["unstable"]
    probe = stability["probe_error"]
    assert [item["selector"] for item in unstable] == ["#real-gone"], unstable
    assert {item["selector"] for item in probe} == {"#start_upload_btn", "#other"}, probe
    assert all(item["probe_error"] is True for item in probe), probe
    assert all(item["after"] == -1 for item in probe), probe
    return "after=-1 不进 unstable，单独进 probe_error（含旧数据兼容）"


def case_full_run_seq() -> str:
    """全量 156 行：序号必须正好 1..156；整体错位一格要被拦下。"""
    with tempfile.TemporaryDirectory(prefix="t13-full-") as tmp:
        root = Path(tmp)
        items = [_item(row, f"s{row}.test", "planned", upload={"steps": 1, "version": 1})
                 for row in range(2, 158)]
        checkpoint, _ = _write_sample(root, items, None)
        out = root / "out"
        code, log = _run(["--checkpoint", str(checkpoint), "--out-dir", str(out)])
        assert code == 0, log
        lines = _read_csv(out / "eval.csv")
        seqs = [int(line.split(",")[0]) for line in lines[1:]]
        assert len(seqs) == 156, len(seqs)
        assert seqs == list(range(1, 157)), (seqs[:5], seqs[-5:])

    with tempfile.TemporaryDirectory(prefix="t13-shift-") as tmp:
        root = Path(tmp)
        # 156 行但整体 +1：行数对、序号错位，正是切片文件会造成的形态
        items = [_item(row, f"s{row}.test", "planned", upload={"steps": 1, "version": 1})
                 for row in range(3, 159)]
        checkpoint, _ = _write_sample(root, items, None)
        out = root / "out"
        code, log = _run(["--checkpoint", str(checkpoint), "--out-dir", str(out)])
        assert code == 3, (code, log)
        assert "序号" in log and "缺号" in log, log
        assert not (out / "eval.csv").exists(), "序号错位却写了 CSV"
    return "156 行 → 序号 1..156 连续；整体错位一格（2..157）→ exit 3，不落盘"


def main() -> int:
    print(f"[导出脚本] {SCRIPT}")
    check("T13 基本导出（列序/无 BOM/JSON）", case_basic_export)
    check("T13 level 推导矩阵", case_level_matrix)
    check("T13 replay 批次记 L3-D", case_replay_is_l3d)
    check("T13 未知 reason → exit 2", case_unknown_reason_fails)
    check("T13 行数断言 156 → exit 3", case_row_count_assertion)
    check("T13 重复 row → exit 2", case_duplicate_rows)
    check("T13 --lenient 降级", case_lenient_downgrade)
    check("T13 --head 记录本批 HEAD", case_head_recorded)
    check("T13b evidence 回退到计划文件", case_evidence_plan_fallback)
    check("T13b evidence 回退到批次目录", case_evidence_batch_fallback)
    check("T13b evidence 缺失 → note 标记", case_evidence_missing)
    check("T13b after=-1 → probe_error", case_probe_error_split)
    check("T13c row=序号，全量断言 1..156", case_full_run_seq)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

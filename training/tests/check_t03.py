"""T03 回归：统计分母、覆盖率、退出码与离线只读（F05–F08）。

对应独立契约只覆盖单点，这里补正反例：重复执行不抬高覆盖率、三种导出同分母、
全跳过/全阻塞不得返回 0、离线不改源库、在线走快照。

运行：python -m training.tests.check_t03
"""
from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training import store, verify_all
from training.config import CONFIG, set_output_dir
from training.models import OperationSequence, OperationStep

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, detail or ""))
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} — {type(exc).__name__}: {exc}")


class _Env:
    """临时输出目录 + CONFIG 还原，避免污染调用方状态。"""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t03-")
        self.root = Path(self.tmp.name)
        self.old = dict(CONFIG)

    def __enter__(self):
        set_output_dir(self.root)
        return self

    def __exit__(self, *exc):
        CONFIG.clear()
        CONFIG.update(self.old)
        self.tmp.cleanup()


def _case(url: str, *, status: str = "passed", checks: list[dict] | None = None,
          repeat: int = 0, reason: str = "") -> dict:
    return {
        "key": f"k:{url}", "url": url, "domain": "example.com", "service_id": "s1",
        "source_row": 2, "status": status, "reason": reason, "sequence": {},
        "run_ids": {}, "probe": {}, "elapsed": 0.0, "repeat": repeat,
        "checks": checks or [
            {"name": n, "ok": True, "reason": "", "detail": {}}
            for n, _ in verify_all.CHECKS
        ],
    }


def case_coverage_unique_urls() -> str:
    one = verify_all.summarize([_case("https://a.test/x"), _case("https://a.test/x", repeat=1)],
                               offline=False, listed=1)
    assert one["rates"]["coverage_rate"]["value"] == 1.0, one["rates"]["coverage_rate"]
    assert one["counts"]["executed"] == 2 and one["counts"]["executed_urls"] == 1
    two = verify_all.summarize([_case("https://a.test/x"), _case("https://b.test/y")],
                               offline=False, listed=2)
    assert two["rates"]["coverage_rate"]["value"] == 1.0, two["rates"]["coverage_rate"]
    half = verify_all.summarize([_case("https://a.test/x"), _case("https://a.test/x", repeat=1)],
                                offline=False, listed=2)
    assert half["rates"]["coverage_rate"]["value"] == 0.5, half["rates"]["coverage_rate"]
    assert half["counts"]["executed_urls"] == 1
    return "repeat 不抬高覆盖率；独立 URL 计数正确"


def case_exports_share_denominator() -> str:
    checks = [
        {"name": n, "ok": True, "reason": "", "detail": {}, "executed": i < 3}
        for i, (n, _) in enumerate(verify_all.CHECKS)
    ]
    case = _case("https://a.test/x", status="ready", checks=checks, repeat=0)
    with _Env() as env:
        totals = verify_all.summarize([case], offline=True, listed=1)
        report = {"schema": "verify_report/1", "generated_at": "t",
                  "reproducible": {
                      "command": "test", "seed": 7, "repeat": 1, "file_size": 2048,
                      "input_file": "cases.xlsx", "input_sha256": "a" * 64,
                      "db_path": "db.sqlite", "db_sha256": "b" * 64,
                  },
                  "status": totals["status"], "totals": totals, "cases": [case]}
        paths = verify_all.write_reports(report, env.root / "out")
        with open(paths["csv"], encoding="utf-8-sig", newline="") as fh:
            row = next(csv.DictReader(fh))
        assert int(row["checks_total"]) == 3, row
        assert int(row["checks_total"]) == totals["by_url"][0]["checks_total"], (
            row, totals["by_url"][0])
        md = Path(paths["markdown"]).read_text(encoding="utf-8")
        assert "3/3" in md or "| 3 |" in md, md[:400]
        # 未执行项既不进分子也不进分母
        assert totals["rates"]["check_pass_rate"]["denominator"] == 3
        assert totals["rates"]["check_pass_rate"]["value"] == 1.0
    return "CSV/JSON/Markdown 同为 3/3，未执行项不进分母"


def _write_input(root: Path, url: str) -> Path:
    from openpyxl import Workbook

    path = root / "cases.xlsx"
    book = Workbook()
    book.active.append(["域名", "URL", "IP", "国家"])
    book.active.append(["example.com", url, "", ""])
    book.save(path)
    return path


def _run_offline(cfg_root: Path, db: Path, url: str, out: Path) -> int:
    argv = ["--offline", "--db", str(db), "--input", str(_write_input(cfg_root, url)),
            "--output-dir", str(out)]
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return verify_all.main(argv)


def case_exit_codes() -> str:
    with _Env() as env:
        # 1) 库能读但没有对应服务：全跳过 -> 8
        store.init_db()
        code_skipped = _run_offline(env.root, Path(CONFIG["db_path"]),
                                    "https://none.test/x", env.root / "out1")
        assert code_skipped == verify_all.EXIT_INCOMPLETE, code_skipped

        # 2) 有服务但序列是 generated：blocked -> 8
        sid = store.upsert_service({"url": "https://gen.test/x", "domain": "gen.test"})
        seq = OperationSequence(site_url="https://gen.test/x", domain="gen.test",
                                seq_type="upload", status="generated",
                                steps=[OperationStep(1, "navigate", value="<ENTRY_URL>")])
        seq.variables = seq.declared_variables()
        store.save_sequence(sid, seq)
        code_blocked = _run_offline(env.root, Path(CONFIG["db_path"]),
                                    "https://gen.test/x", env.root / "out2")
        assert code_blocked == verify_all.EXIT_INCOMPLETE, code_blocked
        return f"全跳过={code_skipped}，阻塞={code_blocked}（均为 {verify_all.EXIT_INCOMPLETE}）"


def case_offline_readonly_and_missing_schema() -> str:
    with _Env() as env:
        store.init_db()
        db = Path(CONFIG["db_path"])
        conn = store.connect()
        conn.execute("UPDATE schema_meta SET value='sentinel' WHERE key='schema_version'")
        conn.close()
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        _run_offline(env.root, db, "https://none.test/x", env.root / "out")
        assert hashlib.sha256(db.read_bytes()).hexdigest() == before, "离线运行改写了源库"

        # 只有无关表的库：离线应返回 3 且不建表
        bare = env.root / "bare.db"
        sqlite = __import__("sqlite3")
        c = sqlite.connect(bare)
        c.execute("CREATE TABLE t(x INTEGER)")
        c.commit()
        c.close()
        bare_before = hashlib.sha256(bare.read_bytes()).hexdigest()
        code = _run_offline(env.root, bare, "https://none.test/x", env.root / "out_bare")
        assert code == 3, code
        assert hashlib.sha256(bare.read_bytes()).hexdigest() == bare_before, "缺表库被改写"
    return "离线不改源库；缺表返回 3 且不建表"


def case_online_snapshot_isolated() -> str:
    with _Env() as env:
        store.init_db()
        source = Path(CONFIG["db_path"])
        before = hashlib.sha256(source.read_bytes()).hexdigest()
        snap = verify_all._snapshot_db(source, env.root / "snap.sqlite")
        assert snap.is_file() and snap.stat().st_size > 0
        # 对快照写入不得影响源库
        set_output_dir(env.root / "snapwork")
        CONFIG["db_path"] = str(snap)
        store.init_db()
        store.upsert_service({"url": "https://snap.test/x", "domain": "snap.test"})
        assert hashlib.sha256(source.read_bytes()).hexdigest() == before, "快照写入污染了源库"
    return "在线快照可写、源库字节不变"


def main() -> int:
    check("F05 覆盖率按独立 URL", case_coverage_unique_urls)
    check("F06 三种导出同分母", case_exports_share_denominator)
    check("F07 全跳过/阻塞非 0", case_exit_codes)
    check("F08 离线只读、缺表不迁移", case_offline_readonly_and_missing_schema)
    check("F08 在线快照隔离", case_online_snapshot_isolated)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
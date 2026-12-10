"""T13c 回归：多批 `eval.csv` 的序号覆盖对账（scripts/check_coverage.py）。

背景：156 行要分批跑，`row` 在 T13c 起是**台账序号**。两批之间只要有一段错位或者
留一格空号，156 汇总就会整体错位/重复，而单批导出看不出这个问题——每批自己都是
「20 行、连续」的。所以必须有一个跨批的覆盖检查。

覆盖：

1. 两批首尾相接（1..20 + 21..40）→ 通过，输出 4 列 `coverage.csv`，提示下一批 41 起；
2. 两批重叠（1..20 + 20..39）→ 通过，但把 seq 20 列为「复测」（这是 R6 批 1/批 2 的真实形态）；
3. 中间缺一格（1..20 + 22..40）→ exit 3，缺号列出来；
4. 同一 seq 指向不同 URL → exit 3（行号错位，不是复测）；
5. 批次标签取自 `eval.json.batch_id`，不是目录名；
6. 输入路径不存在 → exit 2，不落盘。

全部本地：临时目录造假 eval.csv，子进程调用脚本，不联网。

运行：python -m training.tests.check_t13c
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training.tests.check_t11 import check, RESULTS  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_coverage.py"
COLUMNS = ["seq", "url", "batch", "level"]


def _run(args: list[str]) -> tuple[int, str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=120,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _batch(root: Path, name: str, batch_id: str, seqs: list[int],
           url_for=None) -> Path:
    """造一个批次目录：eval.csv + eval.json（batch_id 只放 JSON 里，测标签来源）。"""
    run = root / "runs" / name
    run.mkdir(parents=True, exist_ok=True)
    url_for = url_for or (lambda seq: f"https://s{seq}.test")
    with (run / "eval.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["row", "url", "level", "sequence_id", "version",
                         "status", "reason", "evidence", "date", "exit_ip"])
        for seq in seqs:
            writer.writerow([seq, url_for(seq), "L1", "", 0, "planned",
                             "PLANNED", f"runs/{name}", "2026-12-08", "95.40.235.250"])
    (run / "eval.json").write_text(json.dumps({
        "batch_id": batch_id, "head": "bd231b0", "counts": {"L1": len(seqs)},
    }, ensure_ascii=False), encoding="utf-8")
    return run


def _read(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def case_contiguous_ok() -> str:
    with tempfile.TemporaryDirectory(prefix="t13c-ok-") as tmp:
        root = Path(tmp)
        first = _batch(root, "20261208-100000-a", "batch_a", list(range(1, 21)))
        second = _batch(root, "20261208-110000-b", "batch_b", list(range(21, 41)))
        out = root / "coverage.csv"
        code, log = _run(["--eval", str(first / "eval.csv"), "--eval", str(second / "eval.csv"),
                          "--out", str(out)])
        assert code == 0, log
        rows = _read(out)
        assert len(rows) == 40, len(rows)
        assert list(rows[0]) == COLUMNS, rows[0]
        assert [int(r["seq"]) for r in rows] == list(range(1, 41)), rows[:3]
        assert {r["batch"] for r in rows} == {"batch_a", "batch_b"}, rows[0]
        assert "seq 41" in log, log
        return "1..20 + 21..40 → 40 行、4 列、批次标签取 eval.json、提示下一批 41 起"


def case_overlap_listed() -> str:
    with tempfile.TemporaryDirectory(prefix="t13c-dup-") as tmp:
        root = Path(tmp)
        # R6 真实形态：批 1 = 序号 1..20，批 2 = 序号 20..39（row 21 重复）
        first = _batch(root, "20261208-145919-a", "batch_r6_1", list(range(1, 21)),
                       url_for=lambda seq: "https://freefilesshares.com" if seq == 20
                       else f"https://s{seq}.test")
        second = _batch(root, "20261208-183418-b", "batch_r6_2", list(range(20, 40)),
                        url_for=lambda seq: "https://freefilesshares.com" if seq == 20
                        else f"https://s{seq}.test")
        out = root / "coverage.csv"
        code, log = _run(["--eval", str(first), "--eval", str(second), "--out", str(out)])
        assert code == 0, log
        assert "seq 20" in log and "复测" in log, log
        assert "冲突" not in log, log
        rows = _read(out)
        # T21：coverage.csv 本身按 seq 唯一（后一批覆盖前一批），不再写复测行
        assert len(rows) == 39, len(rows)
        assert len({r["seq"] for r in rows}) == 39, "coverage 必须是唯一 seq"
        assert "batch_rows=40" in log and "unique_seq=39" in log, log
        assert "seq 40" in log, log
        return "重叠 seq 20 列为复测（明细 40 行 / 唯一 39 行），coverage.csv 只留 39 行"


def case_gap_fails() -> str:
    with tempfile.TemporaryDirectory(prefix="t13c-gap-") as tmp:
        root = Path(tmp)
        first = _batch(root, "20261208-100000-a", "batch_a", list(range(1, 21)))
        second = _batch(root, "20261208-110000-b", "batch_b", list(range(22, 41)))
        out = root / "coverage.csv"
        code, log = _run(["--eval", str(first), "--eval", str(second), "--out", str(out)])
        assert code == 3, (code, log)
        assert "缺号" in log and "21" in log, log
        return "缺 seq 21 → exit 3，缺号列出来"


def case_conflict_fails() -> str:
    with tempfile.TemporaryDirectory(prefix="t13c-conf-") as tmp:
        root = Path(tmp)
        # 两批都覆盖 seq 20，但 URL 不同 → 不是复测，是行号错位
        first = _batch(root, "20261208-100000-a", "batch_a", list(range(1, 21)),
                       url_for=lambda seq: "https://wrong.test" if seq == 20 else f"https://s{seq}.test")
        second = _batch(root, "20261208-110000-b", "batch_b", list(range(20, 41)),
                        url_for=lambda seq: "https://right.test" if seq == 20 else f"https://s{seq}.test")
        out = root / "coverage.csv"
        code, log = _run(["--eval", str(first), "--eval", str(second), "--out", str(out)])
        assert code == 3, (code, log)
        assert "冲突" in log and "seq 20" in log, log
        return "同一 seq 指向不同 URL → exit 3（行号错位）"


def case_missing_input() -> str:
    with tempfile.TemporaryDirectory(prefix="t13c-miss-") as tmp:
        root = Path(tmp)
        out = root / "coverage.csv"
        code, log = _run(["--eval", str(root / "nope"), "--out", str(out)])
        assert code == 2, (code, log)
        assert not out.exists(), "输入有问题却写了 coverage.csv"
        return "输入路径不存在 → exit 2，不落盘"


def case_directory_input() -> str:
    with tempfile.TemporaryDirectory(prefix="t13c-dir-") as tmp:
        root = Path(tmp)
        _batch(root, "20261208-100000-a", "batch_a", list(range(1, 21)))
        _batch(root, "20261208-110000-b", "batch_b", list(range(21, 41)))
        out = root / "coverage.csv"
        code, log = _run(["--eval", str(root), "--out", str(out)])
        assert code == 0, log
        assert len(_read(out)) == 40, log
        assert "batch_a" in log and "batch_b" in log, log
        return "传目录也能递归汇总（两批 → 40 行）"


def main() -> int:
    print(f"[覆盖脚本] {SCRIPT}")
    check("T13c 两批相接 → 通过", case_contiguous_ok)
    check("T13c 重叠只列复测", case_overlap_listed)
    check("T13c 缺号 → exit 3", case_gap_fails)
    check("T13c 同 seq 不同 URL → exit 3", case_conflict_fails)
    check("T13c 输入缺失 → exit 2", case_missing_input)
    check("T13c 目录输入递归汇总", case_directory_input)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

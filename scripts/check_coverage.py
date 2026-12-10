#!/usr/bin/env python3
"""T13c：把多批 `eval.csv` 合成一张覆盖率表 ``coverage.csv``（协议 §3/§8）。

为什么要有这个脚本：分批跑 156 行时，「哪几行已经有了、哪几行还空着、有没有两批
撞在同一行」全靠人肉对账，一不留神就把 40 行当成 40 个不同站点。这里只做三件事：

1. 汇总：读入多个 ``eval.csv``（文件或目录，目录递归找），输出固定 4 列
   ``seq,url,batch,level``，按 ``seq`` 升序；
2. 断言：序号必须**连续无缺口**（1..max 全覆盖），否则退出码 3；
3. 列单：同一 ``seq`` 出现在多批 → 只列出来（复测是有意的，不算错）；
   但同一 ``seq`` 对应**不同 URL** → 说明行号错位了，退出码 3；
4. 两套计数（T16）：``batch_rows``（明细行数）与 ``unique_seq``（按序号去重，
   复测取最近一批的 level）。**对外报告只引用 unique 那一套**。

``seq`` 就是 ``eval.csv`` 的 ``row`` 列（T13c 起 = 台账序号 = ``source_row - 1``）。

退出码：0 通过；2 输入/参数错误；3 覆盖断言失败（缺口或 URL 冲突）。

运行::

    python scripts/check_coverage.py \\
        --eval <批1>/eval.csv --eval <批2>/eval.csv --out <目录>/coverage.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

COLUMNS = ("seq", "url", "batch", "level")


def _find_eval_files(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    if target.is_dir():
        found = sorted(target.rglob("eval.csv"))
        # 目录里可能嵌着 batch1/batch2 各自一份，按路径去重后返回
        return list(dict.fromkeys(found))
    return []


def _batch_label(eval_path: Path) -> str:
    """批次标签：优先 eval.json 里的 batch_id，其次 run 目录名。"""
    sidecar = eval_path.with_name("eval.json")
    if sidecar.is_file():
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
            if data.get("batch_id"):
                return str(data["batch_id"])
        except Exception:  # noqa: BLE001 - 旁证文件坏了不该拖垮汇总
            pass
    return eval_path.parent.name


def collect(paths: list[str]) -> tuple[list[dict], list[str]]:
    """读入所有 eval.csv，返回 (行, 问题)。"""
    rows: list[dict] = []
    problems: list[str] = []
    seen_files: set[Path] = set()
    for raw in paths:
        target = Path(raw)
        files = _find_eval_files(target)
        if not files:
            problems.append(f"没有找到 eval.csv: {target}")
            continue
        for file in files:
            resolved = file.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            batch = _batch_label(file)
            with file.open(encoding="utf-8", newline="") as handle:
                for record in csv.DictReader(handle):
                    try:
                        seq = int(record.get("row") or 0)
                    except (TypeError, ValueError):
                        problems.append(f"{file}: row 不是整数: {record.get('row')!r}")
                        continue
                    rows.append({
                        "seq": seq,
                        "url": str(record.get("url") or ""),
                        "batch": batch,
                        "level": str(record.get("level") or ""),
                    })
    rows.sort(key=lambda r: (r["seq"], r["batch"]))
    return rows, problems


def analyse(rows: list[dict]) -> tuple[list[int], list[dict], list[dict]]:
    """返回 (缺号, 重复项, 冲突项)。

    - 缺号：1..max(seq) 里没有出现的序号；
    - 重复项：同一 seq 被多批覆盖（复测，允许，列出备查）；
    - 冲突项：同一 seq 在不同批次里 URL 不同（行号错位的硬证据）。
    """
    by_seq: dict[int, list[dict]] = {}
    for row in rows:
        by_seq.setdefault(row["seq"], []).append(row)

    top = max(by_seq) if by_seq else 0
    missing = [seq for seq in range(1, top + 1) if seq not in by_seq]

    duplicates: list[dict] = []
    conflicts: list[dict] = []
    for seq, group in sorted(by_seq.items()):
        if len(group) < 2:
            continue
        urls = {row["url"] for row in group}
        entry = {"seq": seq, "batches": [row["batch"] for row in group], "urls": sorted(urls)}
        duplicates.append(entry)
        if len(urls) > 1:
            conflicts.append(entry)
    return missing, duplicates, conflicts


def _level_counts(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["level"]] = counts.get(row["level"], 0) + 1
    return dict(sorted(counts.items()))


def unique_rows(rows: list[dict]) -> list[dict]:
    """同一 seq 只留一行：取**最近一批**（batch 标签里带时间戳，字符串序即时间序）。

    复测是有意的（协议 §8），但汇总口径必须按序号去重；否则同一站会被数两次，
    「99 行 / 5 批」这种说法就会变成 100 个站点。
    """
    latest: dict[int, dict] = {}
    for row in rows:
        prev = latest.get(row["seq"])
        if prev is None or row["batch"] > prev["batch"]:
            latest[row["seq"]] = row
    return [latest[seq] for seq in sorted(latest)]


def write_coverage(rows: list[dict], out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(COLUMNS)
        for row in rows:
            writer.writerow([row[column] for column in COLUMNS])
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="多批 eval.csv → coverage.csv（序号覆盖对账）")
    parser.add_argument("--eval", action="append", default=[], required=True,
                        help="eval.csv 或其所在目录，可多次")
    parser.add_argument("--out", default="coverage.csv", help="输出文件（默认 ./coverage.csv）")
    args = parser.parse_args(argv)

    rows, problems = collect(args.eval)
    if problems:
        for problem in problems:
            print(f"[错误] {problem}")
        print(f"[失败] 输入有问题（{len(problems)} 项），未写入任何文件")
        return 2
    if not rows:
        print("[失败] 没有读到任何行（eval.csv 是空的？）")
        return 2

    missing, duplicates, conflicts = analyse(rows)
    # T21（F-R7-04）：coverage.csv 本身按 seq 唯一——同一站被后一批重测时，
    # 表里必须只剩**最近一批**的结论（R7 覆盖 R6）。旧实现把复测行也写进去，
    # 下游按 seq 一读就会拿到两行、甚至拿到旧的 L1。
    unique = unique_rows(rows)
    out = write_coverage(unique, Path(args.out))

    top = max(row["seq"] for row in rows)
    batches = list(dict.fromkeys(row["batch"] for row in rows))
    print(f"[完成] {len(rows)} 行 / {len(batches)} 批 → {out}（按 seq 去重后 {len(unique)} 行）")
    print(f"[批次] {'、'.join(batches)}")
    print(f"[覆盖] 序号 1..{top}；缺号 {len(missing)} 个 {missing[:10]}")

    # T16：两套计数。批次行数会把复测算两次，跨批汇总只认 unique_seq 这一套。
    batch_counts = _level_counts(rows)
    unique_counts = _level_counts(unique)
    print(f"[计数] batch_rows={len(rows)} level={batch_counts}")
    print(f"[计数] unique_seq={len(unique)} level={unique_counts}（跨批汇总用这一套）")
    level_diff = [seq for seq in (row["seq"] for row in duplicates)
                  if len({r["level"] for r in rows if r["seq"] == seq}) > 1]
    if level_diff:
        print(f"[计数] 复测站 level 不一致（按最近一批计）：seq {level_diff}")
    for entry in duplicates:
        flag = "冲突" if entry in conflicts else "复测"
        print(f"[重复] seq {entry['seq']}（{flag}）：{'、'.join(entry['batches'])} → {entry['urls']}")

    if missing or conflicts:
        if missing:
            print(f"[失败] 覆盖有缺口：{missing}")
        if conflicts:
            print(f"[失败] 同一 seq 指向不同 URL（行号错位）：{[c['seq'] for c in conflicts]}")
        return 3

    print(f"[下一步] 下一批从 seq {top + 1} 起（当前已连续覆盖 1..{top}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

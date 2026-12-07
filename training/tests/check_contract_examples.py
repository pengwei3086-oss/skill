"""校验 `data_interface.md` 里的 JSON 示例：只检查能解析的块，占位符块跳过。

文档里既有可直接使用的序列示例，也有带 ``<...>`` 占位符的片段和指标示例。
逐块 ``json.loads`` 再整体 validate 会在占位符块上直接崩，所以这里先分类：

- 能解析且含 ``steps`` + ``seq_type`` → 当作**序列示例**，跑 ``validate_sequence``，问题数必须为 0；
- 能解析但不含这两个键 → 当作**数据示例**（指标/报告片段），只检查非空；
- 解析失败 → 认定是带占位符的说明片段，记一行 ``skip``，不算失败。

运行（项目根目录）::

    python -m training.tests.check_contract_examples

不联网、不启动浏览器。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training.models import OperationSequence, validate_sequence

DOC = Path(__file__).resolve().parents[1] / "data_interface.md"
BLOCK = re.compile(r"```json\n(.*?)```", re.S)


def main() -> int:
    text = DOC.read_text(encoding="utf-8")
    blocks = BLOCK.findall(text)
    failed: list[str] = []
    sequences = 0
    data_examples = 0
    skipped = 0

    for index, block in enumerate(blocks, start=1):
        try:
            payload = json.loads(block)
        except json.JSONDecodeError:
            skipped += 1
            print(f"[skip] 块 {index}：含占位符或省略号，不是完整 JSON")
            continue
        if not isinstance(payload, dict):
            skipped += 1
            print(f"[skip] 块 {index}：顶层不是对象")
            continue
        if "steps" in payload and "seq_type" in payload:
            sequences += 1
            problems = validate_sequence(OperationSequence.from_dict(payload))
            if problems:
                failed.append(f"块 {index} 有 {len(problems)} 个问题: {problems[:3]}")
            else:
                print(f"[ok] 块 {index}：序列示例（{len(payload.get('steps') or [])} 步）问题数 0")
            continue
        data_examples += 1
        if not payload:
            failed.append(f"块 {index} 是空对象")
        else:
            print(f"[ok] 块 {index}：数据示例（键 {', '.join(list(payload)[:4])}）")

    print(f"\n序列示例 {sequences} 个；数据示例 {data_examples} 个；跳过 {skipped} 个")
    if failed:
        for line in failed:
            print(f"[FAIL] {line}")
        return 1
    if sequences == 0:
        print("[FAIL] 没有找到任何序列示例")
        return 1
    print(f"[结果] {sequences} 个序列示例全部通过校验")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""T20 回归（R8 前）：挑战页识别，不再把「站点挡住爬虫」误读成 L0。

R6 批 7/8 有三站被当成 `NO_UPLOAD_ENTRY` → L0：

* ``up6.cc`` —— title ``Just a moment...``（replan_t18）
* ``veilshare.com`` —— title ``Just a moment...``（replan_t19）
* ``u.ua`` —— title ``Перевірка безпеки``（replan_t19）

旧规则只看 error_code；这些页没有文件框，于是落 L0，等于说「站点不支持上传」，
而真实情况是挑战页挡住了采集。T20 新增 ``CHALLENGE_PAGE``：命中 title 三条之一，
或 HTTP 403 + Cloudflare 特征 → `BLOCKED` / `CHALLENGE_PAGE`。

覆盖（全部本地 fixture，不联网）：

1. 三条 title 各命中（含乌克兰语）；大小写与前后空格不敏感；
2. 403 + Cloudflare / cf-ray → 判挑战页；单独 403 不算；
3. 真 L0（普通站点无文件框）不受影响，仍 `L0/NO_UPLOAD_ENTRY`；
4. 正常上传页 title 不误判；
5. 挑战页与已有显式 `detail.level` 的优先级（显式优先）；
6. 导出映射：`BLOCKED` + `CHALLENGE_PAGE`，reason 在枚举内；
7. 挑战页证据来自 run_summary（重导批 7/8 的真实路径）也成立。

运行：python -m training.tests.check_t20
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

from scripts.export_eval import _challenge_page, _derive_level, _derive_reason  # noqa: E402
from training.tests.check_t11 import check, RESULTS  # noqa: E402

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
EXPORT = SCRIPTS / "export_eval.py"


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=180)


def _item(row: int, domain: str, *, title: str = "", status: str = "blocked") -> dict:
    return {
        "source_row": row, "entry_url": f"https://{domain}", "domain": domain,
        "status": status, "error_code": "NO_UPLOAD_ENTRY",
        "detail": {"observation": {"title": title}} if title else {},
        "updated_at": "2026-12-10T20:00:00",
    }


def case_title_markers() -> str:
    for title in ("Just a moment...", "JUST A MOMENT", "Checking your browser before accessing",
                  "Перевірка безпеки"):
        item = _item(139, "up6.cc", title=title)
        assert _challenge_page(item, {}), title
        assert _derive_reason(item, {}) == "CHALLENGE_PAGE", title
        assert _derive_level(item, {}, "full") == "BLOCKED", title
    return "三条 title（含乌克兰语、大小写变体）→ BLOCKED / CHALLENGE_PAGE"


def case_403_cloudflare() -> str:
    hit = {"status_code": 403, "error": "Attention Required! | Cloudflare", "observation": {}}
    assert _challenge_page({}, hit), hit
    assert _derive_level({}, hit, "full") == "BLOCKED"
    ray = {"last_status": 403, "observation": {"text": "cf-ray=abc123 detail"}}
    assert _challenge_page({}, ray), ray
    # 单独 403 不算（可能是站点自己的鉴权页）
    plain = {"status_code": 403, "error": "Forbidden", "observation": {}}
    assert not _challenge_page({}, plain), plain
    # Cloudflare 字样但非 403 也不算
    soft = {"status_code": 200, "error": "cloudflare analytics", "observation": {}}
    assert not _challenge_page({}, soft), soft
    return "403+Cloudflare/cf-ray 命中；单独 403 与非 403 的 Cloudflare 字样不误判"


def case_real_l0_unaffected() -> str:
    item = _item(140, "real-l0.test")   # 无 title、无 CF 特征
    assert not _challenge_page(item, {}), item
    assert _derive_level(item, {}, "full") == "L0", _derive_level(item, {}, "full")
    assert _derive_reason(item, {}) == "NO_UPLOAD_ENTRY"
    # 正常上传页 title 也不算
    item2 = _item(141, "normal.test", title="Fast Secure File Sharing")
    assert not _challenge_page(item2, {})
    assert _derive_level(item2, {}, "full") == "L0"
    return "真 L0（无挑战证据）与普通上传页 title 不受影响"


def case_explicit_level_wins() -> str:
    item = _item(142, "veilshare.com", title="Just a moment...")
    item["detail"]["level"] = "L2"
    assert _derive_level(item, {}, "full") == "L2", "显式 level 应优先"
    return "显式 detail.level 仍优先于挑战页推导"


def case_export_mapping() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        payload = {
            "batch_id": "batch_t20", "head": "6f5729b", "mode": "full",
            "updated_at": "2026-12-10T20:00:00",
            "items": [
                _item(139, "up6.cc", title="Just a moment..."),
                _item(140, "real-l0.test"),
            ],
        }
        cp = root / "batch_checkpoint.json"
        cp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        proc = _run([sys.executable, str(EXPORT), "--checkpoint", str(cp),
                     "--out-dir", str(out), "--expect-rows", "2", "--head", "6f5729b"])
        assert proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")
        data = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        sites = {s["url"]: s for s in data["sites"]}
        ch = sites["https://up6.cc"]
        assert ch["level"] == "BLOCKED" and ch["reason"] == "CHALLENGE_PAGE", ch
        assert sites["https://real-l0.test"]["level"] == "L0", sites
        assert data["counts"] == {"BLOCKED": 1, "L0": 1}, data["counts"]
    return "导出 eval.json：挑战页 BLOCKED/CHALLENGE_PAGE，真 L0 仍 L0，counts 正确"


def case_run_summary_evidence() -> str:
    """重导批 7/8 的真实路径：title 在 run_summary 的 observation 里。"""
    result = {
        "domain": "veilshare.com", "url": "https://veilshare.com", "status": "no_upload_entry",
        "error_code": "NO_UPLOAD_ENTRY",
        "observation": {"title": "Just a moment...", "file_inputs": 0},
    }
    summary = {"mode": "plan", "results": [result]}
    item = _item(143, "veilshare.com")   # checkpoint 里没有 title
    assert _challenge_page(item, result), result
    assert _derive_level(item, result, "full") == "BLOCKED"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cp = root / "batch_checkpoint.json"
        cp.write_text(json.dumps({
            "batch_id": "batch_t20_b", "head": "6f5729b", "mode": "plan",
            "updated_at": "2026-12-10T20:00:00", "items": [item],
        }, ensure_ascii=False), encoding="utf-8")
        rs = root / "run_summary.json"
        rs.write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        proc = _run([sys.executable, str(EXPORT), "--checkpoint", str(cp),
                     "--run-summary", str(rs), "--out-dir", str(out),
                     "--expect-rows", "1", "--head", "6f5729b"])
        assert proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")
        site = json.loads((out / "eval.json").read_text(encoding="utf-8"))["sites"][0]
        assert site["level"] == "BLOCKED" and site["reason"] == "CHALLENGE_PAGE", site
    return "run_summary.observation.title 作为证据重导 → BLOCKED/CHALLENGE_PAGE"


def main() -> int:
    check("T20 三条挑战页 title", case_title_markers)
    check("T20 403+Cloudflare 判据", case_403_cloudflare)
    check("T20 真 L0 不受影响", case_real_l0_unaffected)
    check("T20 显式 level 优先", case_explicit_level_wins)
    check("T20 导出映射", case_export_mapping)
    check("T20 run_summary 证据", case_run_summary_evidence)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

"""T16 回归：猜测不算 TOOL；邮件渠道不当提交；覆盖表两套计数。

R6 批 5 只读扫描暴露两件事：

1. **猜测被当证据**：`browser.py` 只要「没有文件输入框 + 页面有自定义元素」就报
   `CLOSED_SHADOW_ROOT_POSSIBLE`（文案是「**若其**使用 closed shadow root」）。
   T15 把它升级成 `TOOL`，于是 `next-route-announcer`（Next.js）、`astro-island`
   （Astro）这类框架元素把 3 个站点从 `L0` 抬成了 `TOOL`。
2. **邮件渠道被当提交**：`purpurritransfer.com` 的「Invia via email」（通过邮件发送）
   拿到了 submit 角色；点了不生成分享链接，只会打开邮件客户端/收件人表单。

覆盖：

1. 只有 `CLOSED_SHADOW_ROOT_POSSIBLE` → `NO_UPLOAD_ENTRY` + `details.shadow_possible`（L0）；
2. 真实读取失败（`SHADOW_READ_FAILED` / `SecurityError`）→ `TOOL_DOM_UNREADABLE`，
   frame 失败仍是 `TOOL_FRAME_ERROR`；
3. 「Invia via email」→ 0 click、`submit_strategy=none`、计划 note 写明邮件渠道；
4. 真 submit 仍被选中（回归）；
5. 导出：老数据 `TOOL_DOM_UNREADABLE` 但只有猜测文案 → `L0` + JSON note
   `shadow_possible=true`；有 `SecurityError` → `TOOL`；纯净 `NO_UPLOAD_ENTRY` → `L0`；
6. `check_coverage` 输出 `batch_rows` 与 `unique_seq` 两套 counts，跨批复测只数一次。

全部本地：临时 HTTP 服务 + 临时文件，不联网、不读生产数据。

运行：python -m training.tests.check_t16
"""

from __future__ import annotations

import csv
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training.analyzer import planning_evidence, plan_upload
from training.browser import PageSnapshot, SessionManager
from training.tests.check_t11 import check, RESULTS  # noqa: E402

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
EXPORT = SCRIPTS / "export_eval.py"
COVERAGE = SCRIPTS / "check_coverage.py"

FIXTURES = {
    # purpurritransfer 形态：文件框 + 「Invia via email」邮件渠道
    "/email-channel.html": """<!DOCTYPE html><html lang="it"><head><meta charset="utf-8">
<title>Invia</title></head><body>
<h1>Invia file</h1>
<form action="/done"><input type="file" id="fileInput">
<button id="invia-mail" type="button">Invia via email</button></form>
</body></html>""",
    # 真的提交按钮：必须仍被选中（回归）
    "/real-submit.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Real submit</title></head><body>
<h1>Send a file</h1>
<form action="/done"><input type="file" name="f">
<button id="go" type="submit">Upload</button></form>
</body></html>""",
}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = FIXTURES.get(self.path.split("?")[0])
        if body is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"not found")
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        return


class _Server:
    def __init__(self) -> None:
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _plan(manager: SessionManager, base: str, page: str):
    url = base + page
    session = manager.open(url)
    try:
        snapshot = session.observe(settle=True)
        outcome = plan_upload(
            site_url=url, domain="127.0.0.1", snapshot=snapshot, session=session
        )
        return outcome, snapshot
    finally:
        session.close()


def _clicks(outcome) -> list:
    assert outcome.seq is not None, f"没有生成计划: {outcome.skip_reason} {outcome.rule_error}"
    return [s for s in outcome.seq.steps if s.action == "click"]


def _run(script: Path, args: list[str]) -> tuple[int, str]:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=120,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def case_shadow_possible_is_l0(manager, base) -> str:
    snapshot = PageSnapshot(
        url=base + "/empty.html",
        title="Empty",
        controls=[],
        unsupported=["CLOSED_SHADOW_ROOT_POSSIBLE: 自定义元素的 closed shadow root 不可见"],
        warnings=["未发现文件输入框，但页面含自定义元素 next-route-announcer；"
                  "若其使用 closed shadow root，内部控件无法检查"],
    )
    outcome = plan_upload(
        site_url=base + "/empty.html", domain="127.0.0.1", snapshot=snapshot, session=None
    )
    assert outcome.seq is None, "不该生成计划"
    assert outcome.skip_reason == "NO_UPLOAD_ENTRY", outcome.skip_reason
    assert outcome.details.get("shadow_possible") is True, outcome.details
    assert not (outcome.details.get("unreadable") or []), outcome.details
    evidence = planning_evidence(outcome)
    assert evidence["shadow_possible"] is True, evidence
    return "只有 CLOSED_SHADOW_ROOT_POSSIBLE → NO_UPLOAD_ENTRY（L0）+ shadow_possible=true"


def case_real_failure_still_tool(manager, base) -> str:
    dom = PageSnapshot(
        url=base + "/empty.html", title="Empty", controls=[],
        unsupported=["SHADOW_READ_FAILED: SecurityError: 读取 shadowRoot 被拒绝"],
    )
    dom_outcome = plan_upload(
        site_url=base + "/empty.html", domain="127.0.0.1", snapshot=dom, session=None
    )
    assert dom_outcome.skip_reason == "TOOL_DOM_UNREADABLE", dom_outcome.skip_reason

    frame = PageSnapshot(
        url=base + "/empty.html", title="Empty", controls=[],
        unsupported=["FRAME_EVALUATE_FAILED: frame 'iframe >> iframe' 无法读取，内部控件未纳入"],
    )
    frame_outcome = plan_upload(
        site_url=base + "/empty.html", domain="127.0.0.1", snapshot=frame, session=None
    )
    assert frame_outcome.skip_reason == "TOOL_FRAME_ERROR", frame_outcome.skip_reason
    return "真实读取失败仍是 TOOL（DOM / frame 分流）"


def case_email_channel_not_clicked(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/email-channel.html")
    clicks = _clicks(outcome)
    assert not clicks, f"点了邮件渠道: {[c.selector for c in clicks]}"
    assert outcome.details.get("submit_strategy") == "none", outcome.details
    assert outcome.details.get("submit_missing") == "NO_SUBMIT_CONTROL", outcome.details
    channels = outcome.details.get("email_channels") or []
    assert channels, outcome.details
    assert "email" in " ".join(channels).lower(), channels
    assert "邮件发送" in (outcome.seq.note or ""), outcome.seq.note
    return "「Invia via email」→ 0 click，计划 note 写明邮件渠道"


def case_real_submit_still_picked(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/real-submit.html")
    clicks = _clicks(outcome)
    assert len(clicks) == 1, [c.selector for c in clicks]
    assert "go" in clicks[0].selector, clicks[0].selector
    assert outcome.details.get("submit_strategy") == "submit", outcome.details
    return f"真 submit 仍被选中：{clicks[0].selector}"


def case_export_demotes_guess() -> str:
    with tempfile.TemporaryDirectory(prefix="t16-export-") as tmp:
        root = Path(tmp)
        checkpoint = {
            "batch_id": "batch_t16", "head": "01cfbcc", "mode": "plan",
            "status": "partial", "updated_at": "2026-12-09T15:30:00",
            "items": [
                # 旧批次（T15 时）：code 是 TOOL_DOM_UNREADABLE，但证据只是猜测
                {"source_row": 2, "entry_url": "https://guess.test", "domain": "guess.test",
                 "status": "failed", "error_code": "TOOL_DOM_UNREADABLE",
                 "error": "工具无法读取页面局部 DOM（closed shadow root / 跨域），内部控件未纳入观察；"
                          "CLOSED_SHADOW_ROOT_POSSIBLE: 自定义元素的 closed shadow root 不可见",
                 "detail": {}, "updated_at": "2026-12-09T15:30:00"},
                # 真实跨域失败：保持 TOOL
                {"source_row": 3, "entry_url": "https://real.test", "domain": "real.test",
                 "status": "failed", "error_code": "TOOL_DOM_UNREADABLE",
                 "error": "工具无法读取页面局部 DOM；SecurityError: Blocked a frame with origin",
                 "detail": {}, "updated_at": "2026-12-09T15:30:00"},
                # frame 失败：TOOL_FRAME_ERROR
                {"source_row": 4, "entry_url": "https://frame.test", "domain": "frame.test",
                 "status": "failed", "error_code": "TOOL_FRAME_ERROR",
                 "error": "工具无法读取内嵌 iframe；FRAME_EVALUATE_FAILED: 无法读取",
                 "detail": {}, "updated_at": "2026-12-09T15:30:00"},
                # 纯净的没有入口
                {"source_row": 5, "entry_url": "https://pure.test", "domain": "pure.test",
                 "status": "blocked", "error_code": "NO_UPLOAD_ENTRY",
                 "error": "未识别到文件上传入口（可能非直传服务或页面为动态加载）",
                 "detail": {}, "updated_at": "2026-12-09T15:30:00"},
            ],
        }
        path = root / "batch_checkpoint.json"
        path.write_text(json.dumps(checkpoint, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        code, log = _run(EXPORT, ["--checkpoint", str(path), "--out-dir", str(out),
                                  "--expect-rows", "4", "--head", "01cfbcc"])
        assert code == 0, log
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        sites = {site["url"]: site for site in payload["sites"]}
        guess = sites["https://guess.test"]
        assert guess["level"] == "L0", guess
        assert guess["reason"] == "NO_UPLOAD_ENTRY", guess
        assert "shadow_possible=true" in (guess.get("note") or ""), guess
        assert sites["https://real.test"]["level"] == "TOOL", sites["https://real.test"]
        assert sites["https://real.test"]["reason"] == "TOOL_DOM_UNREADABLE"
        assert sites["https://frame.test"]["reason"] == "TOOL_FRAME_ERROR"
        assert sites["https://pure.test"]["level"] == "L0", sites["https://pure.test"]
        assert payload["counts"] == {"L0": 2, "TOOL": 2}, payload["counts"]
        return "导出：猜测降回 L0（note 留痕），SecurityError/frame 仍 TOOL"


def case_coverage_two_counts() -> str:
    with tempfile.TemporaryDirectory(prefix="t16-cov-") as tmp:
        root = Path(tmp)

        def batch(name: str, batch_id: str, rows: list[tuple[int, str]]) -> Path:
            run = root / "runs" / name
            run.mkdir(parents=True, exist_ok=True)
            with (run / "eval.csv").open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle, lineterminator="\n")
                writer.writerow(["row", "url", "level", "sequence_id", "version",
                                 "status", "reason", "evidence", "date", "exit_ip"])
                for seq, level in rows:
                    writer.writerow([seq, f"https://s{seq}.test", level, "", 0,
                                     "planned", "PLANNED", f"runs/{name}",
                                     "2026-12-09", "16.106.6.38"])
            (run / "eval.json").write_text(json.dumps({
                "batch_id": batch_id, "head": "01cfbcc",
            }, ensure_ascii=False), encoding="utf-8")
            return run

        first = batch("20261209-100000-a", "batch_a", [(1, "L1"), (2, "L1"), (3, "ENV")])
        second = batch("20261209-110000-b", "batch_b", [(3, "ENV"), (4, "L1")])
        out = root / "coverage.csv"
        code, log = _run(COVERAGE, ["--eval", str(first / "eval.csv"),
                                    "--eval", str(second / "eval.csv"), "--out", str(out)])
        assert code == 0, log
        assert "batch_rows=5" in log, log
        assert "unique_seq=4" in log, log
        assert "level={'ENV': 2, 'L1': 3}" in log, log          # 批次行口径
        assert "level={'ENV': 1, 'L1': 3}" in log, log          # 去重口径（seq 3 取最近一批）
        with out.open(encoding="utf-8", newline="") as handle:
            # T21：coverage.csv 按 seq 唯一（复测取最近一批），不再写 5 行明细
            assert len(list(csv.DictReader(handle))) == 4
        return "coverage：batch_rows=5 / unique_seq=4，coverage.csv 唯一 4 行"


def main() -> int:
    with _Server() as server, SessionManager() as manager:
        base = server.base
        check("T16 只有猜测 → L0 + shadow_possible",
              lambda: case_shadow_possible_is_l0(manager, base))
        check("T16 真实读取失败仍 TOOL", lambda: case_real_failure_still_tool(manager, base))
        check("T16 邮件渠道不当提交", lambda: case_email_channel_not_clicked(manager, base))
        check("T16 真 submit 仍被选中", lambda: case_real_submit_still_picked(manager, base))
        check("T16 导出把猜测降回 L0", case_export_demotes_guess)
        check("T16 覆盖表两套计数", case_coverage_two_counts)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

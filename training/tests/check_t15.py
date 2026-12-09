"""T15 回归：「返回/上一步」不当提交；读不到 DOM 统一记 TOOL。

R6 批 4 只读扫描暴露两类问题（发现时未改代码，先记账）：

1. **返回按钮被当提交**：`filetransferx.com` 的 `#send-pick-back`「← Back」因为 id
   里带 `send` 拿到了 `submit` 角色，生成的计划第 4 步写的是「提交上传」——
   真上传时会退回选文件之前。T14 的菜单/开关规则拦不住它。
2. **读不到 DOM 仍落 L0**：`fromsmash.com` 报 `CLOSED_SHADOW_ROOT_POSSIBLE`
   （自定义元素的 closed shadow root 不可见），旧逻辑记 `NO_UPLOAD_ENTRY` + `L0`。
   T14 只覆盖了 `FRAME_EVALUATE_FAILED`，shadow root / 跨域是同一个问题的另一种写法。

覆盖：

1. `#send-pick-back`「← Back」→ 0 click，`submit_missing=NO_SUBMIT_CONTROL`；
2. 返回类词表用**词边界**：`Previous` 算返回、`Preview` 不算（子串 `prev` 会误伤）；
3. 真 submit（`Upload`，在 form 里）仍被选中，计划里恰好一步 click；
4. `upload_trigger` 不能单独当提交：`<a role=button href=/upload>Upload</a>` 0 click，
   `<button>Upload</button>` 仍被选中；
5. 快照有 `CLOSED_SHADOW_ROOT_POSSIBLE`（猜测）→ `NO_UPLOAD_ENTRY` + `shadow_possible`；
   真实读取失败（`SHADOW_READ_FAILED` / `SecurityError`）才是 `TOOL_DOM_UNREADABLE`（T16 起）；
6. 导出映射：`TOOL_DOM_UNREADABLE` / 老数据（`NO_UPLOAD_ENTRY` + shadow 文案）→ `TOOL`，
   frame 老数据仍是 `TOOL_FRAME_ERROR`，纯净 `NO_UPLOAD_ENTRY` 仍是 `L0`。

全部本地：只连 127.0.0.1 的临时 HTTP 服务；导出用临时文件，不联网、不读生产数据。

运行：python -m training.tests.check_t15
"""

from __future__ import annotations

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

from training.analyzer import _is_back_like, plan_upload
from training.browser import ControlInfo, PageSnapshot, SessionManager
from training.plan_validator import Candidate
from training.tests.check_t11 import check, RESULTS  # noqa: E402

EXPORT = Path(__file__).resolve().parents[2] / "scripts" / "export_eval.py"

FIXTURES = {
    # filetransferx 形态：文件框 + 「← Back」，id 里带 send 所以拿到了 submit 角色
    "/back-arrow.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Send files</title></head><body>
<h1>Send Files</h1>
<form action="/done"><input type="file" id="send-file-input">
<button id="send-pick-back" type="button">← Back</button></form>
</body></html>""",
    # 返回类词表：Previous/Return 要拦，Preview 不能误伤（子串 prev）
    "/back-words.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Words</title></head><body>
<h1>Send a file</h1>
<form action="/done"><input type="file" name="f">
<button id="p1" type="button">Previous</button>
<button id="p2" type="button">Preview files</button>
<button id="r1" type="button">Return to start</button></form>
</body></html>""",
    # 真的提交按钮：必须仍被选中（回归）
    "/real-submit.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Real submit</title></head><body>
<h1>Send a file</h1>
<form action="/done"><input type="file" name="f">
<button id="go" type="submit">Upload</button></form>
</body></html>""",
    # upload_trigger 单独当提交：<a role=button href> 是导航，不能点
    "/nav-upload.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Nav upload</title></head><body>
<h1>Send a file</h1>
<div class="box"><input type="file" name="f">
<a id="navup" role="button" href="/upload">Upload</a></div>
</body></html>""",
    # 只有 upload_trigger 的真按钮：选择即上传，仍要选中
    "/button-upload.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Button upload</title></head><body>
<h1>Send a file</h1>
<div class="box"><input type="file" name="f">
<button id="bu" type="button">Upload</button></div>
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


def case_back_arrow_not_clicked(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/back-arrow.html")
    clicks = _clicks(outcome)
    assert not clicks, f"把「← Back」当提交点了: {[c.selector for c in clicks]}"
    assert outcome.details.get("submit_strategy") == "none", outcome.details
    assert outcome.details.get("submit_missing") == "NO_SUBMIT_CONTROL", outcome.details
    selectors = [s.selector for s in outcome.seq.steps if s.action == "upload_file"]
    assert selectors, [s.action for s in outcome.seq.steps]
    return "「← Back」→ 0 click，计划只剩选文件 + 等待 + 取链"


def case_back_words_boundary(manager, base) -> str:
    """词边界回归：`\\bprev\\b` 不该命中 `Preview`。

    直接构 Candidate：这些按钮没有任何角色（文案里没有 upload/submit 词），
    `CandidateSet.from_snapshot` 会把它们丢掉，用它测 `_is_back_like` 是测不到的。
    """
    def candidate(cid: str, text: str):
        control = ControlInfo(
            tag="button", control_type="button", selector=f"#{cid}", id=cid,
            text=text, extra={"in_form": True, "near_file": True},
        )
        return Candidate(index=1, control=control, roles=["submit"], score=5.0)

    assert _is_back_like(candidate("p1", "Previous")), "Previous 应判为返回"
    assert _is_back_like(candidate("r1", "Return to start")), "Return 应判为返回"
    assert _is_back_like(candidate("b1", "← Back")), "箭头应判为返回"
    assert not _is_back_like(candidate("p2", "Preview files")), "Preview 被 \\bprev\\b 误伤了"
    assert not _is_back_like(candidate("u1", "Upload")), "Upload 不该判为返回"

    outcome, _ = _plan(manager, base, "/back-words.html")
    clicks = _clicks(outcome)
    assert not clicks, f"返回类按钮被点了: {[c.selector for c in clicks]}"
    return "Previous/Return/箭头拦住，Preview 不误伤"


def case_real_submit_still_picked(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/real-submit.html")
    clicks = _clicks(outcome)
    assert len(clicks) == 1, [c.selector for c in clicks]
    assert "go" in clicks[0].selector, clicks[0].selector
    assert outcome.details.get("submit_strategy") == "submit", outcome.details
    return f"真 submit 仍被选中：{clicks[0].selector}"


def case_upload_trigger_needs_button(manager, base) -> str:
    nav_outcome, _ = _plan(manager, base, "/nav-upload.html")
    nav_clicks = _clicks(nav_outcome)
    assert not nav_clicks, f"``<a role=button href>`` 被当提交点了: {[c.selector for c in nav_clicks]}"
    assert nav_outcome.details.get("submit_strategy") == "none", nav_outcome.details

    ok_outcome, _ = _plan(manager, base, "/button-upload.html")
    ok_clicks = _clicks(ok_outcome)
    assert len(ok_clicks) == 1, [c.selector for c in ok_clicks]
    assert "bu" in ok_clicks[0].selector, ok_clicks[0].selector
    return "upload_trigger 只有真 button 才当提交，<a role=button href> 被拦"


def case_shadow_root_maps_to_tool(manager, base) -> str:
    """T15 原意是「closed shadow 也算读不到」；T16 起只有**真实**读取失败才算。

    这里保留两类断言：猜测型（`CLOSED_SHADOW_ROOT_POSSIBLE`）落回 `NO_UPLOAD_ENTRY`
    并标 `shadow_possible`，真实异常（`SHADOW_READ_FAILED` / `SecurityError`）才是
    `TOOL_DOM_UNREADABLE`；开放 shadow root 的 warning 从头到尾都不算读不到。
    """
    guess = PageSnapshot(
        url=base + "/empty.html",
        title="Empty",
        controls=[],
        unsupported=["CLOSED_SHADOW_ROOT_POSSIBLE: 自定义元素的 closed shadow root 不可见"],
    )
    outcome = plan_upload(
        site_url=base + "/empty.html", domain="127.0.0.1", snapshot=guess, session=None
    )
    assert outcome.seq is None, "不该生成计划"
    assert outcome.skip_reason == "NO_UPLOAD_ENTRY", outcome.skip_reason
    assert outcome.details.get("shadow_possible") is True, outcome.details

    failed = PageSnapshot(
        url=base + "/empty.html",
        title="Empty",
        controls=[],
        unsupported=["SHADOW_READ_FAILED: SecurityError: 读取 shadowRoot 被拒绝"],
    )
    failed_outcome = plan_upload(
        site_url=base + "/empty.html", domain="127.0.0.1", snapshot=failed, session=None
    )
    assert failed_outcome.skip_reason == "TOOL_DOM_UNREADABLE", failed_outcome.skip_reason
    hits = failed_outcome.details.get("unreadable") or []
    assert hits and "SHADOW_READ_FAILED" in hits[0], failed_outcome.details

    # 开放 shadow root 是**能读**的（browser 会穿透采集），不能因为 warning 里
    # 出现 "shadow root" 就判成读不到——那样会把真的没入口的站点误升级成 TOOL。
    open_shadow = PageSnapshot(
        url=base + "/open-shadow.html",
        title="Open shadow",
        controls=[],
        warnings=["检测到 1 个开放 shadow root，已尝试穿透采集"],
    )
    open_outcome = plan_upload(
        site_url=base + "/open-shadow.html", domain="127.0.0.1",
        snapshot=open_shadow, session=None,
    )
    assert open_outcome.skip_reason == "NO_UPLOAD_ENTRY", open_outcome.skip_reason
    assert not (open_outcome.details.get("unreadable") or []), open_outcome.details
    return "猜测 → L0（shadow_possible）；真实读取失败 → TOOL_DOM_UNREADABLE；开放 shadow 不误判"


def case_export_maps_unreadable(manager, base) -> str:
    with tempfile.TemporaryDirectory(prefix="t15-export-") as tmp:
        root = Path(tmp)
        checkpoint = {
            "batch_id": "batch_t15", "head": "dbdbdef", "mode": "plan",
            "status": "partial", "updated_at": "2026-12-09T13:40:00",
            "items": [
                {"source_row": 2, "entry_url": "https://shadow.test", "domain": "shadow.test",
                 "status": "failed", "error_code": "TOOL_DOM_UNREADABLE", "detail": {},
                 "error": "工具无法读取页面局部 DOM；SHADOW_READ_FAILED: SecurityError 读取 shadowRoot 被拒绝",
                 "updated_at": "2026-12-09T13:40:00"},
                # 老数据：code 仍是 NO_UPLOAD_ENTRY，只有猜测型 shadow 文案 → T16 起仍是 L0
                {"source_row": 3, "entry_url": "https://legacy-shadow.test",
                 "domain": "legacy-shadow.test",
                 "status": "blocked", "error_code": "NO_UPLOAD_ENTRY",
                 "error": "未识别到文件上传入口；CLOSED_SHADOW_ROOT_POSSIBLE: 自定义元素的 closed shadow root 不可见",
                 "detail": {}, "updated_at": "2026-12-09T13:40:00"},
                # T14 的 frame 老数据不能被这次改动带偏
                {"source_row": 4, "entry_url": "https://legacy-frame.test",
                 "domain": "legacy-frame.test",
                 "status": "blocked", "error_code": "NO_UPLOAD_ENTRY",
                 "error": "未识别到文件上传入口；FRAME_EVALUATE_FAILED: frame 'iframe >> iframe' 无法读取",
                 "detail": {}, "updated_at": "2026-12-09T13:40:00"},
                # 纯净的「没有入口」仍是 L0
                {"source_row": 5, "entry_url": "https://pure.test", "domain": "pure.test",
                 "status": "blocked", "error_code": "NO_UPLOAD_ENTRY",
                 "error": "未识别到文件上传入口（可能非直传服务或页面为动态加载）",
                 "detail": {}, "updated_at": "2026-12-09T13:40:00"},
            ],
        }
        path = root / "batch_checkpoint.json"
        path.write_text(json.dumps(checkpoint, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, str(EXPORT), "--checkpoint", str(path), "--out-dir", str(out),
             "--expect-rows", "4", "--head", "dbdbdef"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=120,
        )
        log = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode == 0, log
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        sites = {site["url"]: site for site in payload["sites"]}
        assert sites["https://shadow.test"]["level"] == "TOOL", sites["https://shadow.test"]
        assert sites["https://shadow.test"]["reason"] == "TOOL_DOM_UNREADABLE"
        # T16：只有猜测型 shadow 文案的老数据不再算 TOOL，落 L0 并在 note 留痕
        assert sites["https://legacy-shadow.test"]["level"] == "L0", sites["https://legacy-shadow.test"]
        assert sites["https://legacy-shadow.test"]["reason"] == "NO_UPLOAD_ENTRY"
        assert "shadow_possible=true" in (sites["https://legacy-shadow.test"]["note"] or "")
        assert sites["https://legacy-frame.test"]["reason"] == "TOOL_FRAME_ERROR"
        assert sites["https://pure.test"]["level"] == "L0", sites["https://pure.test"]
        assert payload["counts"] == {"TOOL": 2, "L0": 2}, payload["counts"]
        return "导出：真实读取失败落 TOOL，只有猜测的 shadow 文案落 L0（T16 口径）"


def main() -> int:
    with _Server() as server, SessionManager() as manager:
        base = server.base
        check("T15 「← Back」不当提交（filetransferx 形态）",
              lambda: case_back_arrow_not_clicked(manager, base))
        check("T15 返回类词表用词边界", lambda: case_back_words_boundary(manager, base))
        check("T15 真 submit 仍被选中", lambda: case_real_submit_still_picked(manager, base))
        check("T15 upload_trigger 需 button 语义且非导航",
              lambda: case_upload_trigger_needs_button(manager, base))
        check("T15/T16 closed shadow 猜测 → L0，真实读取失败 → TOOL",
              lambda: case_shadow_root_maps_to_tool(manager, base))
        check("T15 导出映射 TOOL / L0 分流", lambda: case_export_maps_unreadable(manager, base))
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

"""T17 回归：提交按钮的表单归属、联系/反馈类排除、守卫文案、执行期护栏。

R6 批 6 只读扫描暴露两类误选（当时未改代码）：

1. **联系/反馈表单的 submit 被当上传提交**：`secureeu.eu` 的 `#contactSubmit`
   「Send Message」（页面有 `#contactForm` / `#contactName` / `#contactEmail` /
   `#contactMessage`）、`styloshare.com` 的「Send Feedback」。它们都是**真** `type=submit`，
   文案也命中 send/submit，只是表单用途不是上传——真跑会把消息/反馈发给站点。
2. **守卫文案被当控件名**：`share2file.com` 的 `#send` 记成「Select a file first」
   （未选文件时的提示），下游会以为按钮叫“先选文件”。

覆盖：

1. 双 form（联系 + 上传）→ 只选上传 form 的 submit；
2. 只有联系 form、文件框在表单外 → 0 click / `NO_SUBMIT_CONTROL`；
3. 守卫文案：`Select a file first` + `aria-label="Send files"` → 取 aria-label，`label_is_guard=true`；
4. 真 submit（`Upload`，form 内有文件框）仍被选中，且不标守卫；
5. 执行期护栏：`#contact-submit` → `SUBMIT_FORM_MISMATCH`（不点）；`#up` → 通过；
   新计划 `params.submit_guard` 与老计划 note 前缀都能被识别为提交点击；
6. 导出：`SUBMIT_FORM_MISMATCH` → `TOOL`，reason 在枚举内。

全部本地：只连 127.0.0.1 的临时 HTTP 服务；导出用临时文件，不联网。

运行：python -m training.tests.check_t17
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

from training.analyzer import plan_upload
from training.browser import PageSnapshot, SessionManager
from training.errors import TrainingError
from training.executor import _guard_submit_form, _is_submit_click
from training.models import OperationStep
from training.tests.check_t11 import check, RESULTS  # noqa: E402

EXPORT = Path(__file__).resolve().parents[2] / "scripts" / "export_eval.py"

FIXTURES = {
    # 同页两个 form：联系表单（无文件框）+ 上传表单（有文件框）
    "/dual-form.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Dual form</title></head><body>
<h1>Send files</h1>
<form id="contactForm" action="/contact">
  <input name="email" type="email"><textarea name="message"></textarea>
  <button id="contact-submit" type="submit">Send Message</button>
</form>
<form id="uploadForm" action="/done">
  <input type="file" id="f" name="f">
  <button id="up" type="submit">Upload</button>
</form>
</body></html>""",
    # 只有联系表单；文件框在表单外（没有可用的上传提交）
    "/contact-only.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Contact only</title></head><body>
<h1>Send a file</h1>
<form id="contactForm" action="/contact">
  <input name="email" type="email">
  <button id="cs" type="submit">Send Message</button>
</form>
<div class="dropzone"><input type="file" id="f" name="f"></div>
</body></html>""",
    # 守卫文案：文本是提示，真名在 aria-label
    "/guard-label.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Guard label</title></head><body>
<h1>Send a file</h1>
<form id="uploadForm" action="/done">
  <input type="file" name="f">
  <button id="send" type="submit" aria-label="Send files">Select a file first</button>
</form>
</body></html>""",
    # 真的上传提交：仍要选中，且不能被标成守卫
    "/real-submit.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Real submit</title></head><body>
<h1>Send a file</h1>
<form action="/done"><input type="file" name="f">
<button id="go" type="submit">Upload</button></form>
</body></html>""",
    "/done": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Done</title></head><body><p>ok</p></body></html>""",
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


def case_dual_form_only_upload(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/dual-form.html")
    clicks = _clicks(outcome)
    selectors = [c.selector for c in clicks]
    assert selectors, "上传 form 里的 submit 没被选中"
    assert any("up" in s for s in selectors), selectors
    assert not any("contact" in s for s in selectors), f"点了联系表单: {selectors}"
    assert outcome.details.get("form_has_file") == 1, outcome.details
    assert outcome.details.get("label_is_guard") is not True, outcome.details
    return f"双 form → 只点上传 form（{selectors[0]}），联系表单没被选"


def case_contact_only_no_click(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/contact-only.html")
    clicks = _clicks(outcome)
    assert not clicks, f"点了联系表单: {[c.selector for c in clicks]}"
    assert outcome.details.get("submit_missing") == "NO_SUBMIT_CONTROL", outcome.details
    assert outcome.details.get("submit_strategy") == "none", outcome.details
    return "只有联系 form + 表单外文件框 → 0 click，NO_SUBMIT_CONTROL"


def case_guard_label(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/guard-label.html")
    clicks = _clicks(outcome)
    assert len(clicks) == 1, [c.selector for c in clicks]
    assert "send" in clicks[0].selector, clicks[0].selector
    assert outcome.details.get("label_is_guard") is True, outcome.details
    assert outcome.details.get("submit_text") == "Send files", outcome.details
    assert clicks[0].control_name == "Send files", clicks[0].control_name
    return "守卫文案 → 取 aria-label「Send files」，label_is_guard=true"


def case_real_submit(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/real-submit.html")
    clicks = _clicks(outcome)
    assert len(clicks) == 1, [c.selector for c in clicks]
    assert "go" in clicks[0].selector, clicks[0].selector
    assert not outcome.details.get("label_is_guard"), outcome.details
    assert outcome.details.get("form_has_file") == 1, outcome.details
    return f"真 submit 仍被选中：{clicks[0].selector}"


def case_executor_guard(manager, base) -> str:
    session = manager.open(base + "/dual-form.html")
    try:
        session.observe(settle=True)
        bad = OperationStep(step=3, action="click", selector="#contact-submit",
                            params={"submit_guard": True}, note="提交上传")
        try:
            _guard_submit_form(session, bad)
        except TrainingError as exc:
            assert getattr(exc, "code", "") == "SUBMIT_FORM_MISMATCH", vars(exc)
            assert "未点击" in exc.message, exc.message
        else:
            raise AssertionError("联系表单的提交没有被护栏拦下")

        good = OperationStep(step=3, action="click", selector="#up",
                             params={"submit_guard": True}, note="提交上传")
        _guard_submit_form(session, good)  # 不抛就算通过

        assert _is_submit_click(OperationStep(step=3, action="click",
                                              params={"submit_guard": True})) is True
        assert _is_submit_click(OperationStep(step=3, action="click",
                                              note="提交上传（文件选中后出现）")) is True
        assert _is_submit_click(OperationStep(step=2, action="click", note="从首页进入上传页")) is False
        return "执行期护栏：联系 form 抛 SUBMIT_FORM_MISMATCH（不点），上传 form 通过"
    finally:
        session.close()


def case_export_maps_tool() -> str:
    with tempfile.TemporaryDirectory(prefix="t17-export-") as tmp:
        root = Path(tmp)
        checkpoint = {
            "batch_id": "batch_t17", "head": "bafe5d7", "mode": "full",
            "status": "partial", "updated_at": "2026-12-09T16:40:00",
            "items": [
                {"source_row": 2, "entry_url": "https://mismatch.test",
                 "domain": "mismatch.test", "status": "failed",
                 "error_code": "SUBMIT_FORM_MISMATCH",
                 "error": "提交控件 #contactSubmit 与文件上传表单不匹配（所属表单里没有文件输入框），已停止执行，未点击",
                 "detail": {"upload": {"steps": 3}}, "updated_at": "2026-12-09T16:40:00"},
            ],
        }
        path = root / "batch_checkpoint.json"
        path.write_text(json.dumps(checkpoint, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, str(EXPORT), "--checkpoint", str(path), "--out-dir", str(out),
             "--expect-rows", "1", "--head", "bafe5d7"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=120,
        )
        log = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode == 0, log
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        site = payload["sites"][0]
        assert site["level"] == "TOOL", site
        assert site["reason"] == "SUBMIT_FORM_MISMATCH", site
        return "导出：SUBMIT_FORM_MISMATCH → TOOL（reason 在枚举内）"


def main() -> int:
    with _Server() as server, SessionManager() as manager:
        base = server.base
        check("T17 双 form 只选上传提交", lambda: case_dual_form_only_upload(manager, base))
        check("T17 只有联系 form → 0 click", lambda: case_contact_only_no_click(manager, base))
        check("T17 守卫文案改取 aria-label", lambda: case_guard_label(manager, base))
        check("T17 真 submit 仍选中", lambda: case_real_submit(manager, base))
        check("T17 执行期护栏 SUBMIT_FORM_MISMATCH", lambda: case_executor_guard(manager, base))
        check("T17 导出映射 TOOL", case_export_maps_tool)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

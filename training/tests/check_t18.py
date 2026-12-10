"""T18 回归：文件选择器合并串判定、disabled 提交、隐藏文件框、阿语/波斯语入口。

R6 批 7（只读规划）暴露的三件事：

1. **文件选择触发器被当提交**（F-R6-14）：`transfernode.link` 的 `#pick-btn` 是
   `<button type="button" aria-label="Add files">`，文案只有 `+`。它拿到 `upload_trigger`
   是因为 `KEYWORDS["upload"]` 里有 `"add file"`（aria-label 命中），而 `_is_file_picker`
   只看 `Candidate.label`（`text` 优先 = `+`）→ 漏判。真提交是 `#send-btn`
   「Launch transfer」（选文件前 `disabled`）。
2. **隐藏文件框被当成没有入口**（F-R6-15）：`up6.cc` 静态页有 5 个 `input[type=file]`，
   其中 `#file1..#file4` 待 JS 展开、`#up6-bulk` 带 `hidden`；入口按钮 `#up6-choose`
   自身也带 `hidden`，文案是阿语「أضف ملفات」。`set_input_files` 对隐藏框同样有效。
3. **disabled 提交的就绪门**：选完文件才启用是常态，规划期要能规划、执行期要等。

覆盖：

1. `#pick-btn`（aria=Add files、text=`+`）不再被选；`#send-btn` 被规划且 `submit_disabled_at_plan=true`；
2. 隐藏文件框可用：`file_inputs_total=1 / visible=0 / file_input_hidden=true`，导航条件用 `element_present`（T21 起，可见/隐藏都算）；
3. 阿语入口链接「أضف ملفات」能被当作入口点进上传页；
4. 阿语 `#add`「أضف ملفات」不是 submit，「إرسال」才是；
5. 执行器：提交按钮 600ms 后启用 → 等得到；始终 disabled → `SUBMIT_CONTROL_DISABLED`（不点）；
6. 导出：`SUBMIT_CONTROL_DISABLED` → `TOOL`。

全部本地：只连 127.0.0.1 临时 HTTP 服务；导出用临时文件，不联网。

运行：python -m training.tests.check_t18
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
from training.browser import SessionManager
from training.errors import TrainingError
from training.executor import _guard_submit_enabled
from training.models import OperationStep
from training.tests.check_t11 import check, RESULTS  # noqa: E402

EXPORT = Path(__file__).resolve().parents[2] / "scripts" / "export_eval.py"

FIXTURES = {
    # F-R6-14 的真实形态：隐藏文件框 + 「+ / Add files」入口 + disabled 的「Launch transfer」
    "/pick-btn.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Pick button</title></head><body>
<h1>Send large files</h1>
<div id="app">
  <input type="file" id="file-input" multiple hidden>
  <button class="portal" id="pick-btn" type="button" aria-label="Add files">
    <span class="core">+</span>
  </button>
  <div class="card-foot">
    <button class="btn" id="send-btn" disabled>Launch transfer</button>
  </div>
</div>
</body></html>""",
    # 隐藏文件框 + 正常提交：规划要接受隐藏框，导航条件不能等 visible
    "/hidden-input.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Hidden input</title></head><body>
<h1>Upload</h1>
<form action="/done">
  <input type="file" id="f" name="f" hidden>
  <button id="go" type="submit">Upload</button>
</form>
</body></html>""",
    # 阿语入口：首页没有文件框，靠「أضف ملفات」链接进上传页
    "/ar-entry.html": """<!DOCTYPE html><html lang="ar-sa" dir="rtl"><head><meta charset="utf-8">
<title>أضف ملفات</title></head><body>
<h1>مرحبا</h1>
<a id="go-upload" href="/ar-upload.html">أضف ملفات</a>
</body></html>""",
    "/ar-upload.html": """<!DOCTYPE html><html lang="ar-sa" dir="rtl"><head><meta charset="utf-8">
<title>رفع</title></head><body>
<form action="/done">
  <input type="file" id="f" name="f" hidden>
  <button id="send" type="submit">إرسال</button>
</form>
</body></html>""",
    # 阿语选择器 + 阿语提交：只有「إرسال」能点
    "/ar-picker.html": """<!DOCTYPE html><html lang="ar-sa" dir="rtl"><head><meta charset="utf-8">
<title>اختر</title></head><body>
<form action="/done">
  <input type="file" id="f" name="f" hidden>
  <button id="add" type="button">أضف ملفات</button>
  <button id="send" type="submit">إرسال</button>
</form>
</body></html>""",
    # 选完文件才启用：600ms 后自动 enable
    "/disabled-submit.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Disabled submit</title></head><body>
<form action="/done">
  <input type="file" id="f" name="f">
  <button id="send-btn" type="submit" disabled>Send</button>
</form>
<script>setTimeout(function(){document.getElementById('send-btn').disabled=false;}, 600);</script>
</body></html>""",
    # 永远 disabled
    "/always-disabled.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Always disabled</title></head><body>
<form action="/done">
  <input type="file" id="f" name="f">
  <button id="send-btn" type="submit" disabled>Send</button>
</form>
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


def case_pick_btn_not_submit(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/pick-btn.html")
    clicks = _clicks(outcome)
    selectors = [c.selector for c in clicks]
    assert selectors, "禁用的 #send-btn 没被规划（T18 要求照样进计划）"
    assert not any("pick-btn" in s for s in selectors), f"点到了文件选择器: {selectors}"
    assert any("send-btn" in s for s in selectors), selectors
    assert outcome.details.get("submit_strategy") == "submit", outcome.details
    assert outcome.details.get("submit_disabled_at_plan") is True, outcome.details
    return f"#pick-btn(Add files) 不再被选；#send-btn 进计划且 disabled_at_plan=true（{selectors[0]}）"


def case_hidden_input_planned(manager, base) -> str:
    outcome, snapshot = _plan(manager, base, "/hidden-input.html")
    assert outcome.seq is not None, outcome.skip_reason
    upload_steps = [s for s in outcome.seq.steps if s.action == "upload_file"]
    assert len(upload_steps) == 1, [s.action for s in outcome.seq.steps]
    assert outcome.details.get("file_inputs_total") == 1, outcome.details
    assert outcome.details.get("file_inputs_visible") == 0, outcome.details
    assert outcome.details.get("file_input_hidden") is True, outcome.details
    expected = outcome.seq.steps[0].expected
    assert expected is not None and expected.type == "element_present", expected
    assert snapshot.file_inputs_total == 1 and snapshot.file_inputs_visible == 0
    return "隐藏文件框照常规划（total=1/visible=0），导航条件用 element_present"


def case_arabic_entry(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/ar-entry.html")
    assert outcome.seq is not None, f"{outcome.skip_reason} {outcome.rule_error}"
    clicks = _clicks(outcome)
    assert clicks, "阿语入口链接没被点"
    assert any("go-upload" in c.selector for c in clicks), [c.selector for c in clicks]
    assert any(c.note and "从首页进入上传页" in c.note for c in clicks), [c.note for c in clicks]
    actions = [s.action for s in outcome.seq.steps]
    assert "upload_file" in actions, actions
    return f"阿语入口「أضف ملفات」进上传页（{actions}）"


def case_arabic_picker_not_submit(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/ar-picker.html")
    clicks = _clicks(outcome)
    selectors = [c.selector for c in clicks]
    assert selectors, "阿语提交没被选中"
    assert not any(s.endswith("#add") or "add" in s for s in selectors), f"点了阿语选择器: {selectors}"
    assert any("send" in s for s in selectors), selectors
    assert outcome.details.get("submit_strategy") == "submit", outcome.details
    return f"阿语「أضف ملفات」不是提交，「إرسال」才是（{selectors[0]}）"


def case_executor_disabled(manager, base) -> str:
    session = manager.open(base + "/disabled-submit.html")
    try:
        session.observe(settle=True)
        step = OperationStep(step=3, action="click", selector="#send-btn",
                             params={"submit_guard": True}, note="提交上传")
        _guard_submit_enabled(session, step)  # 600ms 后启用 → 应当等得到
    finally:
        session.close()

    session = manager.open(base + "/always-disabled.html")
    try:
        session.observe(settle=True)
        step = OperationStep(step=3, action="click", selector="#send-btn",
                             params={"submit_guard": True}, note="提交上传")
        try:
            _guard_submit_enabled(session, step)
        except TrainingError as exc:
            assert getattr(exc, "code", "") == "SUBMIT_CONTROL_DISABLED", vars(exc)
            assert "未点击" in exc.message, exc.message
        else:
            raise AssertionError("一直 disabled 的提交没有被拦住")
    finally:
        session.close()
    return "600ms 后启用 → 等得到；始终 disabled → SUBMIT_CONTROL_DISABLED（不点）"


def case_export_maps_tool() -> str:
    with tempfile.TemporaryDirectory(prefix="t18-export-") as tmp:
        root = Path(tmp)
        checkpoint = {
            "batch_id": "batch_t18", "head": "ea7c4ea", "mode": "full",
            "status": "partial", "updated_at": "2026-12-09T18:50:00",
            "items": [
                {"source_row": 2, "entry_url": "https://disabled.test",
                 "domain": "disabled.test", "status": "failed",
                 "error_code": "SUBMIT_CONTROL_DISABLED",
                 "error": "提交控件 #send-btn 在等待 3000ms 后仍是 disabled，已停止执行，未点击",
                 "detail": {"upload": {"steps": 4}}, "updated_at": "2026-12-09T18:50:00"},
            ],
        }
        path = root / "batch_checkpoint.json"
        path.write_text(json.dumps(checkpoint, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, str(EXPORT), "--checkpoint", str(path), "--out-dir", str(out),
             "--expect-rows", "1", "--head", "ea7c4ea"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=120,
        )
        log = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode == 0, log
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        site = payload["sites"][0]
        assert site["level"] == "TOOL", site
        assert site["reason"] == "SUBMIT_CONTROL_DISABLED", site
        return "导出：SUBMIT_CONTROL_DISABLED → TOOL（reason 在枚举内）"


def main() -> int:
    with _Server() as server, SessionManager() as manager:
        base = server.base
        check("T18 文件选择器(Add files)不当提交", lambda: case_pick_btn_not_submit(manager, base))
        check("T18 隐藏文件框照常规划", lambda: case_hidden_input_planned(manager, base))
        check("T18 阿语入口链接可识别", lambda: case_arabic_entry(manager, base))
        check("T18 阿语选择器不当提交", lambda: case_arabic_picker_not_submit(manager, base))
        check("T18 disabled 提交等启用/超时报错", lambda: case_executor_disabled(manager, base))
        check("T18 导出映射 TOOL", case_export_maps_tool)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

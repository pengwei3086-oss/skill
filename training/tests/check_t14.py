"""T14 回归：菜单/模式开关不当提交；frame 读不到记 TOOL 而非 L0。

R6 批 3 只读扫描暴露两类错判（都没改代码前先记成问题）：

1. **菜单/开关被当提交**：`file.kiwi` 的 `#upload-more-trigger`「More upload actions」、
   `fileshot.io` 的 `#modeUpload`「Encrypted Upload」。文案里带 upload，命中 submit
   关键词，但点下去只展开菜单 / 切模式，不会提交。
2. **读不到 frame 被当成"站点没入口"**：`everytransfer.com` 的 `iframe >> iframe`
   读不到内部控件，旧逻辑记 `NO_UPLOAD_ENTRY` + `L0`——把工具受限算成站点缺失。

覆盖：

1. file.kiwi 风格（文案带 more/actions）→ 0 click；
2. fileshot 风格（文案带 encrypted/mode）→ 0 click；
3. 真 submit（`Upload`，在 form 里）仍被选中，计划里恰好一步 click；
4. `aria-haspopup=menu`（文案是「Send a file」，不含菜单词）→ 0 click，且属性确实被采集；
5. 页面有 `FRAME_EVALUATE_FAILED` → `skip_reason=TOOL_FRAME_ERROR`，`details.frame_errors` 非空；
6. 导出映射：`TOOL_FRAME_ERROR` → `TOOL`；老数据（`NO_UPLOAD_ENTRY` + frame 文案）也 → `TOOL`；
   纯净 `NO_UPLOAD_ENTRY` → `L0`。

全部本地：只连 127.0.0.1 的临时 HTTP 服务；导出用临时文件，不联网、不读生产数据。

运行：python -m training.tests.check_t14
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
from training.tests.check_t11 import check, RESULTS  # noqa: E402

EXPORT = Path(__file__).resolve().parents[2] / "scripts" / "export_eval.py"

FIXTURES = {
    # file.kiwi 形态：文件框 + 「More upload actions」菜单触发器（没有任何属性线索）
    "/kiwi-like.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Kiwi</title></head><body>
<h1>Web folder</h1>
<input type="file" aria-label="Select files" multiple>
<button id="upload-more-trigger">More upload actions</button>
</body></html>""",
    # fileshot 形态：文件框 + 「Encrypted Upload」模式开关
    "/fileshot-like.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Fileshot</title></head><body>
<h1>Share a file</h1>
<div class="box"><input type="file" id="fileInput">
<button id="modeUpload">Encrypted Upload</button></div>
</body></html>""",
    # 真的提交按钮：必须仍被选中（回归）
    "/real-submit.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Real submit</title></head><body>
<h1>Send a file</h1>
<form action="/done"><input type="file" name="f">
<button id="go" type="submit">Upload</button></form>
</body></html>""",
    # 文案里没有菜单词，但属性声明了弹出菜单
    "/menu-role.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Menu role</title></head><body>
<h1>Send a file</h1>
<div class="box"><input type="file" name="f">
<button id="send-file" aria-haspopup="menu">Send a file</button></div>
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


def case_kiwi_menu_not_clicked(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/kiwi-like.html")
    clicks = _clicks(outcome)
    assert not clicks, f"把「More upload actions」当提交点了: {[c.selector for c in clicks]}"
    assert outcome.details.get("submit_strategy") == "none", outcome.details
    assert outcome.details.get("submit_missing") == "NO_SUBMIT_CONTROL", outcome.details
    return "file.kiwi 风格「More upload actions」→ 0 click，按选择即上传"


def case_fileshot_mode_not_clicked(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/fileshot-like.html")
    clicks = _clicks(outcome)
    assert not clicks, f"把「Encrypted Upload」模式开关当提交点了: {[c.selector for c in clicks]}"
    assert outcome.details.get("submit_strategy") == "none", outcome.details
    return "fileshot 风格「Encrypted Upload」→ 0 click"


def case_real_submit_still_picked(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/real-submit.html")
    clicks = _clicks(outcome)
    assert len(clicks) == 1, [c.selector for c in clicks]
    assert "go" in clicks[0].selector, clicks[0].selector
    assert outcome.details.get("submit_strategy") == "submit", outcome.details
    return f"真 submit 仍被选中：{clicks[0].selector}"


def case_aria_haspopup_not_clicked(manager, base) -> str:
    outcome, snapshot = _plan(manager, base, "/menu-role.html")
    buttons = [c for c in snapshot.controls if (c.id or "") == "send-file"]
    assert buttons, "没采到 send-file 按钮"
    assert buttons[0].extra.get("aria_haspopup") == "menu", buttons[0].extra
    clicks = _clicks(outcome)
    assert not clicks, f"aria-haspopup=menu 的按钮被点了: {[c.selector for c in clicks]}"
    assert outcome.details.get("submit_strategy") == "none", outcome.details
    return "aria-haspopup=menu（文案不含菜单词）→ 属性路径拦住，0 click"


def case_frame_error_maps_to_tool(manager, base) -> str:
    snapshot = PageSnapshot(
        url=base + "/empty.html",
        title="Empty",
        controls=[],
        unsupported=["FRAME_EVALUATE_FAILED: frame 'iframe >> iframe' 无法读取，内部控件未纳入"],
    )
    outcome = plan_upload(
        site_url=base + "/empty.html", domain="127.0.0.1", snapshot=snapshot, session=None
    )
    assert outcome.seq is None, "不该生成计划"
    assert outcome.skip_reason == "TOOL_FRAME_ERROR", outcome.skip_reason
    frames = outcome.details.get("frame_errors") or []
    assert frames and "FRAME_EVALUATE_FAILED" in frames[0], outcome.details
    return "frame 读不到 → skip_reason=TOOL_FRAME_ERROR（不再是 NO_UPLOAD_ENTRY）"


def case_export_maps_tool(manager, base) -> str:
    with tempfile.TemporaryDirectory(prefix="t14-export-") as tmp:
        root = Path(tmp)
        checkpoint = {
            "batch_id": "batch_t14", "head": "62e3032", "mode": "plan",
            "status": "partial", "updated_at": "2026-12-09T00:10:00",
            "items": [
                {"source_row": 2, "entry_url": "https://tool.test", "domain": "tool.test",
                 "status": "failed", "error_code": "TOOL_FRAME_ERROR", "detail": {},
                 "updated_at": "2026-12-09T00:10:00"},
                # 老数据：code 还是 NO_UPLOAD_ENTRY，frame 失败只在 error 文案里
                {"source_row": 3, "entry_url": "https://legacy.test", "domain": "legacy.test",
                 "status": "blocked", "error_code": "NO_UPLOAD_ENTRY",
                 "error": "未识别到文件上传入口；FRAME_EVALUATE_FAILED: frame 'iframe >> iframe' 无法读取，内部控件未纳入",
                 "detail": {}, "updated_at": "2026-12-09T00:10:00"},
                # 纯净的「没有入口」仍是 L0
                {"source_row": 4, "entry_url": "https://pure.test", "domain": "pure.test",
                 "status": "blocked", "error_code": "NO_UPLOAD_ENTRY",
                 "error": "未识别到文件上传入口（可能非直传服务或页面为动态加载）",
                 "detail": {}, "updated_at": "2026-12-09T00:10:00"},
            ],
        }
        path = root / "batch_checkpoint.json"
        path.write_text(json.dumps(checkpoint, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, str(EXPORT), "--checkpoint", str(path), "--out-dir", str(out),
             "--expect-rows", "3", "--head", "62e3032"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=120,
        )
        log = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode == 0, log
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        sites = {site["url"]: site for site in payload["sites"]}
        assert sites["https://tool.test"]["level"] == "TOOL", sites["https://tool.test"]
        assert sites["https://tool.test"]["reason"] == "TOOL_FRAME_ERROR"
        assert sites["https://legacy.test"]["level"] == "TOOL", sites["https://legacy.test"]
        assert sites["https://legacy.test"]["reason"] == "TOOL_FRAME_ERROR"
        assert sites["https://pure.test"]["level"] == "L0", sites["https://pure.test"]
        assert sites["https://pure.test"]["reason"] == "NO_UPLOAD_ENTRY"
        assert payload["counts"] == {"TOOL": 2, "L0": 1}, payload["counts"]
        return "导出：TOOL_FRAME_ERROR 与带 frame 文案的老数据都落 TOOL，纯净 NO_UPLOAD_ENTRY 仍是 L0"


def main() -> int:
    with _Server() as server, SessionManager() as manager:
        base = server.base
        check("T14 菜单触发器不当提交（file.kiwi 风格）",
              lambda: case_kiwi_menu_not_clicked(manager, base))
        check("T14 模式开关不当提交（fileshot 风格）",
              lambda: case_fileshot_mode_not_clicked(manager, base))
        check("T14 真 submit 仍被选中", lambda: case_real_submit_still_picked(manager, base))
        check("T14 aria-haspopup=menu 拦得住", lambda: case_aria_haspopup_not_clicked(manager, base))
        check("T14 frame 读不到 → TOOL_FRAME_ERROR", lambda: case_frame_error_maps_to_tool(manager, base))
        check("T14 导出映射 TOOL / L0 分流", lambda: case_export_maps_tool(manager, base))
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

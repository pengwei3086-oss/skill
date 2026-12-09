"""T19 回归：入口链接校验、near_file 收紧、contains_file、0 文件框重观察、L0 note。

R6 批 8（17 站只读）暴露的四个问题：

1. **入口链接跑偏到别的工具**（F-R6-19）：`sharebeam.net` 首页工具菜单里的
   `/heic-to-jpg` 卡片文案带 "upload"（"no upload limit"），被当上传入口点进去，
   用的是 HEIC 转换器的 `#hjFile`，整条计划不指向文件分享功能。
2. **near_file 把 body 当容器**（F-R6-20）：`#sgBtn`（`aria-label="Send a suggestion"`，
   固定定位右下角）是 `<body>` 直接子节点，而全站 file input 也在 body 下 →
   `near_file=true`，绕过 T17 表单归属检查被当提交。
3. **dropzone 容器被当启动按钮**（F-R6-21）：`uploadzipfile.com` 的
   `div[aria-label="Upload a ZIP file"]` 内部就是 `input[type=file]`，点它等于再开一次选择框。
4. **0 文件框不再等**（F-R6-22）：`veilshare.com` / `u.ua` 静态页各有 2 个隐藏 file input，
   但首次观察是 0（SPA 首帧），直接落 L0。

覆盖：

1. 工具页入口（`/heic-to-jpg`）被排除，选真上传入口；
2. 入口点进去没有 file input → 回退试下一个，`entry_attempts` 留痕；
3. 所有入口都失败 → `NO_UPLOAD_ENTRY` + `entry_unobserved=true`；
4. `position:fixed` 的「Send a suggestion」浮标 `near_file=false`，不算提交/启动；
5. 自身含 file input 的 dropzone 不当提交/启动；
6. 0 文件框 → 重观察一次能拿到后加的 file input（`reobserve=file_inputs_appeared`）；
7. 导出：`L0` + `NO_UPLOAD_ENTRY` 的 JSON `note` 统一带 `entry_unobserved=true`。

全部本地：只连 127.0.0.1 的临时 HTTP 服务；导出用临时文件，不联网。

运行：python -m training.tests.check_t19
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

from training.analyzer import _pick_entry_links, plan_upload
from training.browser import SessionManager
from training.plan_validator import CandidateSet
from training.tests.check_t11 import check, RESULTS  # noqa: E402

EXPORT = Path(__file__).resolve().parents[2] / "scripts" / "export_eval.py"

FIXTURES = {
    # 工具菜单 + 真上传入口：/heic-to-jpg 必须被排除
    "/entry-tool.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Tools</title></head><body>
<nav><a href="/">Home</a></nav>
<section>
  <a id="heic" href="/heic-to-jpg">HEIC to JPG — no upload limit</a>
  <a id="up" href="/upload-page.html">Send files</a>
</section>
</body></html>""",
    # 第一候选点进去没有文件框；第二候选才是上传页
    "/entry-two.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Two entries</title></head><body>
<section>
  <a id="bad" href="/sendx">Upload files</a>
  <a id="good" href="/uploadx">Upload files</a>
</section>
</body></html>""",
    # 只有一个「假入口」
    "/entry-bad-only.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Bad entry</title></head><body>
<section><a id="bad" href="/send-info.html">Send files</a></section>
</body></html>""",
    "/send-info.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>No upload here</title></head><body>
<h1>Send us info</h1><p>Marketing page, no upload control.</p>
</body></html>""",
    "/upload-page.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Upload page</title></head><body>
<form action="/done"><input type="file" id="f" name="f">
<button id="go" type="submit">Upload</button></form>
</body></html>""",
    # 固定定位的「建议」浮标 + 正常上传表单
    "/fixed-suggest.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Fixed suggest</title></head><body>
<button id="sgBtn" type="button" aria-label="Send a suggestion"
        style="position:fixed;right:18px;bottom:18px">Suggest</button>
<div id="app">
  <input type="file" id="f" name="f">
  <button id="go" type="submit">Send</button>
</div>
</body></html>""",
    # dropzone 容器：自身含 file input
    "/dropzone.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Dropzone</title></head><body>
<h1>Upload a ZIP</h1>
<div id="dz" role="button" tabindex="0" aria-label="Upload a ZIP file">
  <input type="file" id="f" name="f" class="sr-only">
</div>
</body></html>""",
    # 700ms 后才插入隐藏文件框（SPA 首帧形态）
    "/late-input.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Late input</title></head><body>
<h1>Send a file</h1>
<form id="late" action="/done"></form>
<script>setTimeout(function () {
  var i = document.createElement('input');
  i.type = 'file'; i.name = 'f'; i.id = 'latef';
  document.getElementById('late').appendChild(i);
}, 700);</script>
</body></html>""",
    "/done": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Done</title></head><body><p>ok</p></body></html>""",
}


FIXTURES["/sendx"] = FIXTURES["/send-info.html"]
FIXTURES["/uploadx"] = FIXTURES["/upload-page.html"]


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


def case_tool_entry_excluded(manager, base) -> str:
    url = base + "/entry-tool.html"
    session = manager.open(url)
    try:
        snapshot = session.observe(settle=True)
        candidates = CandidateSet.from_snapshot(snapshot, "upload")
        links = _pick_entry_links(candidates, url)
        hrefs = [str(c.control.extra.get("href") or "") for c in links]
        assert hrefs, "没有任何入口候选"
        assert not any("heic" in h for h in hrefs), hrefs
        assert any("upload-page" in h for h in hrefs), hrefs
    finally:
        session.close()

    outcome, _ = _plan(manager, base, "/entry-tool.html")
    assert outcome.seq is not None, f"{outcome.skip_reason} {outcome.rule_error}"
    clicks = [s for s in outcome.seq.steps if s.action == "click"]
    assert clicks and "up" in clicks[0].selector, [c.selector for c in clicks]
    assert not outcome.details.get("entry_attempts"), outcome.details.get("entry_attempts")
    return "工具页入口 /heic-to-jpg 被排除，只点真入口 /upload-page"


def case_entry_retry(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/entry-two.html")
    assert outcome.seq is not None, f"{outcome.skip_reason} {outcome.rule_error}"
    clicks = [s for s in outcome.seq.steps if s.action == "click"]
    assert clicks, "没有入口点击"
    assert "good" in clicks[0].selector, [c.selector for c in clicks]
    attempts = outcome.details.get("entry_attempts") or []
    assert attempts and attempts[0].get("reason") == "NO_FILE_INPUT", attempts
    assert "bad" in str(attempts[0].get("via")), attempts
    return f"第一个入口没有文件框 → 回退到第二个（attempts={len(attempts)}）"


def case_entry_all_failed(manager, base) -> str:
    outcome, _ = _plan(manager, base, "/entry-bad-only.html")
    assert outcome.seq is None, "不该生成计划"
    assert outcome.skip_reason == "NO_UPLOAD_ENTRY", outcome.skip_reason
    assert outcome.details.get("entry_unobserved") is True, outcome.details
    attempts = outcome.details.get("entry_attempts") or []
    assert attempts and attempts[0].get("reason") == "NO_FILE_INPUT", attempts
    return "所有入口都没文件框 → NO_UPLOAD_ENTRY + entry_unobserved=true"


def case_fixed_suggest_not_submit(manager, base) -> str:
    outcome, snapshot = _plan(manager, base, "/fixed-suggest.html")
    assert outcome.seq is not None, f"{outcome.skip_reason} {outcome.rule_error}"
    by_id = {c.id: c for c in snapshot.controls if c.id}
    assert by_id["sgBtn"].extra.get("near_file") is False, by_id["sgBtn"].extra
    assert by_id["sgBtn"].extra.get("fixed_position") is True, by_id["sgBtn"].extra
    clicks = [s.selector for s in outcome.seq.steps if s.action == "click"]
    assert clicks and "go" in clicks[0], clicks
    assert not any("sgBtn" in s for s in clicks), clicks
    return "fixed 浮标 near_file=false；提交是 #go，不是 #sgBtn"


def case_contains_file_not_start(manager, base) -> str:
    outcome, snapshot = _plan(manager, base, "/dropzone.html")
    assert outcome.seq is not None, outcome.skip_reason
    dz = [c for c in snapshot.controls if c.id == "dz"][0]
    assert dz.extra.get("contains_file") == 1, dz.extra
    clicks = [s.selector for s in outcome.seq.steps if s.action == "click"]
    assert not any("dz" in s for s in clicks), clicks
    assert outcome.details.get("submit_strategy") == "none", outcome.details
    return "dropzone（自身含 file input）不当提交/启动，strategy=none"


def case_reobserve_finds_input(manager, base) -> str:
    outcome, snapshot = _plan(manager, base, "/late-input.html")
    assert snapshot.file_inputs_total == 0, snapshot.file_inputs_total
    assert outcome.seq is not None, f"{outcome.skip_reason} {outcome.rule_error}"
    assert outcome.details.get("reobserve") == "file_inputs_appeared", outcome.details
    assert outcome.details.get("file_inputs_total") == 1, outcome.details
    uploads = [s for s in outcome.seq.steps if s.action == "upload_file"]
    assert len(uploads) == 1, [s.action for s in outcome.seq.steps]
    return "首帧 0 文件框 → 1s 后重观察拿到 #latef，计划成立"


def case_export_entry_unobserved_note() -> str:
    with tempfile.TemporaryDirectory(prefix="t19-export-") as tmp:
        root = Path(tmp)
        checkpoint = {
            "batch_id": "batch_t19", "head": "5a5497f", "mode": "plan",
            "status": "partial", "updated_at": "2026-12-09T19:50:00",
            "items": [
                {"source_row": 2, "entry_url": "https://l0.test", "domain": "l0.test",
                 "status": "blocked", "error_code": "NO_UPLOAD_ENTRY",
                 "error": "未识别到文件上传入口（可能非直传服务或页面为动态加载）",
                 "detail": {"planning": {"entry_unobserved": True}},
                 "updated_at": "2026-12-09T19:50:00"},
                {"source_row": 3, "entry_url": "https://tool.test", "domain": "tool.test",
                 "status": "failed", "error_code": "TOOL_FRAME_ERROR",
                 "error": "工具无法读取内嵌 iframe，内部控件未纳入观察",
                 "detail": {}, "updated_at": "2026-12-09T19:50:00"},
            ],
        }
        path = root / "batch_checkpoint.json"
        path.write_text(json.dumps(checkpoint, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, str(EXPORT), "--checkpoint", str(path), "--out-dir", str(out),
             "--expect-rows", "2", "--head", "5a5497f"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=120,
        )
        log = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode == 0, log
        payload = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        sites = {s["url"]: s for s in payload["sites"]}
        assert sites["https://l0.test"]["level"] == "L0", sites["https://l0.test"]
        assert "entry_unobserved=true" in sites["https://l0.test"]["note"], sites["https://l0.test"]
        assert "entry_unobserved" not in sites["https://tool.test"]["note"], sites["https://tool.test"]
        return "导出：L0/NO_UPLOAD_ENTRY 的 note 带 entry_unobserved=true，TOOL 不带"


def main() -> int:
    with _Server() as server, SessionManager() as manager:
        base = server.base
        check("T19 工具页入口被排除", lambda: case_tool_entry_excluded(manager, base))
        check("T19 入口失败回退下一个", lambda: case_entry_retry(manager, base))
        check("T19 入口全失败 → L0+entry_unobserved", lambda: case_entry_all_failed(manager, base))
        check("T19 fixed 浮标不算提交", lambda: case_fixed_suggest_not_submit(manager, base))
        check("T19 dropzone 不当启动", lambda: case_contains_file_not_start(manager, base))
        check("T19 0 文件框重观察", lambda: case_reobserve_finds_input(manager, base))
        check("T19 导出补 entry_unobserved note", case_export_entry_unobserved_note)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

"""T09 回归：规则规划器的选择器质量（F-08-01 / F-08-02）。

背景（R2-2 实测）：`planned` 的 5 个站点全部没跑通，其中 3 站死在选择器上——
grosfichiers 的 `input[type=file]` 用了随机生成的 `#html5_1k97…`（两次加载 id 不同），
uploadf 的第一个点击落在 `h1 > a` 这种标题链接上。

覆盖：

1. 随机 id（`html5_*`）不被选成 selector，退到唯一属性/结构路径；
2. 有稳定 `name` 时优先用它；
3. 同一页面两次规划得到同一 selector（跨加载一致）；
4. 语义化短 id（`#file-upload`）仍然优先，没被一刀切掉；
5. 页面同时有「标题里的链接」和「form 内的提交按钮」→ 只点按钮；
6. 只有标题链接、没有文件和提交控件 → 不点任何链接，按 `NO_UPLOAD_ENTRY` 停。

运行：python -m training.tests.check_t09
全部本地执行：只连 127.0.0.1 的临时 HTTP 服务，不联网、不调用模型。
"""

from __future__ import annotations

import http.server
import sys
import tempfile
import threading
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training.analyzer import plan_upload
from training.browser import SessionManager

RESULTS: list[tuple[str, bool, str]] = []

FIXTURES = {
    "/random-id.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Random id upload</title></head><body>
<h1>Send a file</h1>
<input type="file" id="html5_1k97ntkksfig3vb1r76rrc1hsl4">
<input type="file" id="radix-:r13:" name="pick">
<form><button type="submit">Upload</button></form>
</body></html>""",
    "/stable-name.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Stable name</title></head><body>
<h1>Send a file</h1>
<input type="file" id="html5_9z8y7x6w5v4u3t2s1r" name="pick">
<form><button type="submit">Upload</button></form>
</body></html>""",
    "/stable-id.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Stable id</title></head><body>
<h1>Send a file</h1>
<form><input type="file" id="file-upload" name="f"><button type="submit">Upload</button></form>
</body></html>""",
    "/heading-link.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Heading link and button</title></head><body>
<header><nav><a href="/form.html">Upload files</a></nav></header>
<h1><a href="/form.html">Upload files</a></h1>
<form><input type="file" name="f"><button type="submit">Upload now</button></form>
</body></html>""",
    "/only-heading-link.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Only heading link</title></head><body>
<h1><a href="/form.html">Upload files</a></h1>
<p>Click the title to start.</p>
</body></html>""",
    "/form.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Form</title></head><body>
<h1>Inner upload</h1>
<form><input type="file" name="f"><button type="submit">Upload</button></form>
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

    def log_message(self, *args):  # 静默
        return


class _Server:
    def __init__(self) -> None:
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, detail or ""))
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} — {type(exc).__name__}: {exc}")


def _plan(manager: SessionManager, base: str, page: str):
    url = base + page
    session = manager.open(url)
    try:
        snapshot = session.observe(settle=True)
        outcome = plan_upload(
            site_url=url, domain="127.0.0.1", snapshot=snapshot, session=session
        )
        return snapshot, outcome, session
    finally:
        session.close()


def _upload_step(outcome):
    assert outcome.seq is not None, f"没有生成计划: {outcome.skip_reason} {outcome.rule_error}"
    step = next((s for s in outcome.seq.steps if s.action == "upload_file"), None)
    assert step is not None, [s.action for s in outcome.seq.steps]
    return step


def case_random_id_not_selector(manager, base) -> str:
    _, outcome, _ = _plan(manager, base, "/random-id.html")
    step = _upload_step(outcome)
    assert "html5_" not in step.selector, step.selector
    assert "radix-" not in step.selector, step.selector
    assert 'name="pick"' in step.selector, f"应选带 name 的文件框: {step.selector}"
    return f"随机 id 被跳过，改选稳定文件框：{step.selector}"


def case_stable_name_preferred(manager, base) -> str:
    _, outcome, _ = _plan(manager, base, "/stable-name.html")
    step = _upload_step(outcome)
    assert 'name="pick"' in step.selector, step.selector
    assert "html5_" not in step.selector, step.selector
    return f"改用稳定属性：{step.selector}"


def case_two_plans_same_selector(manager, base) -> str:
    _, first, _ = _plan(manager, base, "/random-id.html")
    _, second, _ = _plan(manager, base, "/random-id.html")
    a = _upload_step(first).selector
    b = _upload_step(second).selector
    assert a == b, f"两次规划不一致: {a} != {b}"
    return f"两次规划同为 {a}"


def case_semantic_id_still_used(manager, base) -> str:
    _, outcome, _ = _plan(manager, base, "/stable-id.html")
    step = _upload_step(outcome)
    assert step.selector == "#file-upload", step.selector
    return "语义化 id 仍然优先（未被一刀切）"


def case_heading_link_not_clicked(manager, base) -> str:
    _, outcome, _ = _plan(manager, base, "/heading-link.html")
    assert outcome.seq is not None, outcome.skip_reason
    clicks = [s for s in outcome.seq.steps if s.action == "click"]
    assert clicks, "有真实提交按钮却没有点"
    assert len(clicks) == 1, [c.selector for c in clicks]
    selector = clicks[0].selector
    assert "h1" not in selector, f"点到了标题链接: {selector}"
    assert "header" not in selector and "nav" not in selector, selector
    assert selector.startswith("button") or 'type="submit"' in selector, selector
    return f"只点提交按钮：{selector}"


def case_only_heading_link_blocks(manager, base) -> str:
    _, outcome, _ = _plan(manager, base, "/only-heading-link.html")
    assert outcome.seq is None, [s.action for s in outcome.seq.steps]
    assert outcome.skip_reason == "NO_UPLOAD_ENTRY", outcome.skip_reason
    return "只有标题链接 → 不点击、按 NO_UPLOAD_ENTRY 停"


def main() -> int:
    with _Server() as server, SessionManager() as manager:
        base = server.base
        check("F-08-01 随机 id 不当 selector", lambda: case_random_id_not_selector(manager, base))
        check("F-08-01 稳定 name 优先", lambda: case_stable_name_preferred(manager, base))
        check("F-08-01 两次规划选择器一致", lambda: case_two_plans_same_selector(manager, base))
        check("F-08-01 语义化 id 仍优先", lambda: case_semantic_id_still_used(manager, base))
        check("F-08-02 标题链接不被当成提交", lambda: case_heading_link_not_clicked(manager, base))
        check("F-08-02 只有标题链接则阻断", lambda: case_only_heading_link_blocks(manager, base))
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

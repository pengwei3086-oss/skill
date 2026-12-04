"""Step3 验收自测：用本地样例页面验证浏览器会话与定位器修复。

覆盖 todo_training.md Step3 的验收点：

1. 隐藏 file input 仍能被采集到，且能在同一活动页面里选中文件；
2. 同名按钮各自拿到唯一选择器；宽松选择器命中多个时明确失败（不默认点第一个）；
3. 异步出现的控件通过条件等待获得，不必固定 sleep；
4. iframe 内的控件带 frame 上下文，点击/上传能在该 frame 内执行；
5. 页面跳转后旧选择器不再生效，重新观察能得到新页面的控件；
6. 常见 Cookie 浮层能被识别并关闭；
7. open shadow root 可穿透；closed shadow root 明确报“无法检查”，不谎称没有上传控件；
8. 下载事件能等到并落盘；
9. 连续无进展会中止；
10. 结束后没有遗留页面或上下文。

运行（项目根目录）：

    python -m training.tests.check_browser

不联网、不写数据库，产物只落在系统临时目录。
"""

from __future__ import annotations

import http.server
import socketserver
import sys
import tempfile
import threading
import traceback
from functools import partial
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover - 直接执行脚本时
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training.browser import SessionManager
from training.errors import (
    AmbiguousLocatorError,
    LocatorNotFoundError,
    NoProgressError,
    UnsupportedScenario,
)
from training.models import Condition

FIXTURES = Path(__file__).resolve().parent / "fixtures"
RESULTS: list[tuple[str, bool, str]] = []


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:  # noqa: D102 - 静音访问日志
        pass


def _serve() -> tuple[socketserver.ThreadingTCPServer, str]:
    handler = partial(_QuietHandler, directory=str(FIXTURES))
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    return httpd, f"http://127.0.0.1:{port}"


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, detail or ""))
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001 - 自测脚本需要打印全部失败
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} — {type(exc).__name__}: {exc}")
        traceback.print_exc(limit=3)


def _make_test_file(tmp_dir: Path) -> Path:
    path = tmp_dir / "step3-upload-001.txt"
    path.write_bytes(b"step3 test payload\n")
    return path


# --------------------------------------------------------------------------- #
# 场景
# --------------------------------------------------------------------------- #
def case_basic(manager: SessionManager, base: str, sample: Path) -> str:
    session = manager.open(base + "/basic.html")
    try:
        assert not session.error, session.error
        snap = session.observe()
        assert not snap.error, snap.error
        assert snap.title.startswith("Step3 基础样例"), snap.title
        assert snap.lang.startswith("zh"), snap.lang
        assert snap.controls, "没有采集到控件"

        # 1) 隐藏 file input 必须保留
        files = snap.file_inputs
        assert files, [(c.tag, c.selector, c.visible) for c in snap.controls]
        hidden = files[0]
        assert hidden.visible is False, "样例里的 file input 本应是隐藏的"
        assert hidden.selector == "#file-hidden", hidden.selector

        # 2) 同名按钮各自唯一，且选择器带父节点范围
        submits = [c for c in snap.controls if c.control_type == "button" and c.text == "提交"]
        assert len(submits) == 2, [(c.text, c.selector) for c in submits]
        assert all(c.unique for c in submits), [(c.selector, c.match_count) for c in submits]
        assert submits[0].selector != submits[1].selector
        assert submits[0].selector.startswith("#form-a"), submits[0].selector
        assert submits[1].selector.startswith("#form-b"), submits[1].selector

        # 2b) 同级同类按钮：nth-of-type 必须在父节点范围内编号（旧实现按整页累计，会算成第 4 个）
        apply_btn = [c for c in snap.controls if c.text == "应用"]
        assert apply_btn, [(c.text, c.selector) for c in snap.controls]
        apply_btn = apply_btn[0]
        assert apply_btn.selector.startswith("#toolbar > button:nth-of-type(2)"), apply_btn.selector
        assert apply_btn.unique and apply_btn.match_count == 1, apply_btn.match_count
        click = session.act("click", apply_btn.selector)
        assert click.ok, click.error
        assert session.page.inner_text("#toolbar-status") == "已应用", "选择器点错了元素"

        # 宽松选择器命中两个时，动作必须明确失败
        try:
            session.act("click", "button[type=submit]")
            raise AssertionError("命中多个元素时不应执行点击")
        except AmbiguousLocatorError as exc:
            assert exc.match_count == 2, exc.match_count

        # 3) Cookie 浮层识别 + 关闭
        assert any(p.kind == "cookie" for p in snap.popups), snap.popups
        dismissed = session.dismiss_popups()
        assert any(d.get("dismissed") for d in dismissed), dismissed
        assert not session.observe().popups, "关闭后仍识别到浮层"

        # 4) 异步控件：条件等待后出现在下一次观察里
        session.wait_for(Condition("element_visible", target="#async-btn", timeout_ms=5000))
        snap2 = session.observe()
        assert any(c.id == "async-btn" for c in snap2.controls), "异步按钮未进入观察结果"

        # 5) 同一活动页面继续操作：给隐藏 input 选中文件
        result = session.act("upload_file", hidden.selector, str(sample))
        assert result.ok, f"{result.error_code} {result.error}"
        selected = session.page.evaluate(
            "() => document.querySelector('#file-hidden').files.length"
        )
        assert selected == 1, selected

        # 6) 文本输入也能在同一页面继续操作
        fill = session.act("fill", "#note", "hello step3")
        assert fill.ok, fill.error
        assert session.page.input_value("#note") == "hello step3"

        return f"控件 {len(snap.controls)} 个（含隐藏 file input、2 个同名按钮、异步按钮）"
    finally:
        session.close()


def case_iframe(manager: SessionManager, base: str, sample: Path) -> str:
    session = manager.open(base + "/iframe.html")
    try:
        snap = session.observe(settle=True)
        assert not snap.error, snap.error
        assert snap.frames, "没有识别到 iframe"

        inner = [c for c in snap.file_inputs if c.frame]
        assert inner, [(c.selector, c.frame) for c in snap.controls]
        target = inner[0]
        assert "up-frame" in target.frame, target.frame
        assert target.selector == "#inner-file", target.selector

        outer = [c for c in snap.file_inputs if not c.frame]
        assert outer, "主文档的 file input 丢了"

        result = session.act("upload_file", target.selector, str(sample), frame=target.frame)
        assert result.ok, f"{result.error_code} {result.error}"
        count = session.page.frames[1].evaluate(
            "() => document.querySelector('#inner-file').files.length"
        ) if len(session.page.frames) > 1 else 0
        return f"frame={target.frame}，内层已选中文件 {count} 个"
    finally:
        session.close()


def case_navigation(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/nav_a.html")
    try:
        snap = session.observe()
        go = [c for c in snap.controls if c.id == "go"]
        assert go, [(c.tag, c.selector) for c in snap.controls]
        result = session.act("click", go[0].selector)
        assert result.ok, result.error

        session.wait_for(Condition("url_changed", timeout_ms=8000))
        snap2 = session.observe()
        assert "nav_b.html" in snap2.url, snap2.url
        assert snap2.fingerprint() != snap.fingerprint()

        # 旧选择器不应套用到新页面
        try:
            session.act("click", "#go")
            raise AssertionError("跳转后旧选择器仍然可用，不符合预期")
        except LocatorNotFoundError:
            pass

        assert any(c.id == "file-b" for c in snap2.controls), "新页面控件未刷新"
        return f"{snap.url.split('/')[-1]} → {snap2.url.split('/')[-1]}"
    finally:
        session.close()


def case_shadow(manager: SessionManager, base: str, sample: Path) -> str:
    session = manager.open(base + "/shadow.html")
    try:
        snap = session.observe(settle=True)
        in_shadow = [c for c in snap.controls if c.extra.get("in_shadow")]
        assert in_shadow, [(c.tag, c.selector, c.extra) for c in snap.controls]
        target = [c for c in in_shadow if c.control_type == "file_input"][0]
        assert ">>" in target.selector, target.selector

        result = session.act("upload_file", target.selector, str(sample))
        assert result.ok, f"{result.error_code} {result.error}"
        return f"open shadow 定位: {target.selector}"
    finally:
        session.close()


def case_closed_shadow(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/closed.html")
    try:
        snap = session.observe(settle=True)
        assert not snap.file_inputs, "closed shadow 里的控件不应该被算作可操作控件"
        assert any("closed shadow root" in w for w in snap.warnings), snap.warnings
        assert any(u.startswith("CLOSED_SHADOW_ROOT_POSSIBLE") for u in snap.unsupported), snap.unsupported
        return "已明确标注 closed shadow root 不可检查"
    finally:
        session.close()


def case_download(manager: SessionManager, base: str, tmp_dir: Path) -> str:
    session = manager.open(base + "/download.html")
    target = tmp_dir / "downloaded.txt"
    try:
        path = session.click_and_download("#dl", save_path=str(target))
        assert Path(path).exists(), path
        assert Path(path).read_bytes() == b"step3-sample-payload\n"
        return f"落盘 {Path(path).name}，内容一致"
    finally:
        session.close()


def case_no_progress(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/basic.html")
    try:
        # 先等页面自身的异步控件出现，避免背景变化被误判成“有进展”
        session.wait_for(Condition("element_visible", target="#async-btn", timeout_ms=5000))
        session.max_no_progress = 2
        raised = False
        for _ in range(6):
            try:
                session.act("click", "#noop")
            except NoProgressError:
                raised = True
                break
        assert raised, "连续无进展没有中止"
        return f"连续 {session.consecutive_no_progress} 步无变化后中止"
    finally:
        session.close()


def case_unsupported_condition(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/basic.html")
    try:
        try:
            session.wait_for(Condition("hash_matches", value="<ORIGINAL_SHA256>"))
            raise AssertionError("会话层不应处理 hash_matches")
        except UnsupportedScenario as exc:
            assert "CONDITION_NOT_BROWSER_LEVEL" in exc.reason, exc.reason
        return "执行器语义的条件在会话层明确拒绝"
    finally:
        session.close()


def case_new_tab(manager: SessionManager, base: str) -> str:
    """target=_blank 打开的新标签页必须被接管，而不是只计数。"""
    session = manager.open(base + "/newtab.html")
    try:
        result = session.act("click", "#open")
        assert result.ok, result.error
        snapshot = session.observe(settle=True)
        pages = [p.url for p in session.context.pages if not p.is_closed()]
        assert len(pages) >= 2, pages
        assert session.page.url.endswith("/basic.html"), session.page.url
        assert snapshot.url.endswith("/basic.html"), snapshot.url
        assert any("标签页" in w for w in snapshot.warnings), snapshot.warnings
        return f"接管新标签页: {session.page.url.rsplit('/', 1)[-1]}（共 {len(pages)} 个标签页）"
    finally:
        session.close()


def case_cleanup(manager: SessionManager) -> str:
    stats = manager.stats()
    assert stats["sessions_alive"] == 0, stats
    contexts = len(manager._browser.contexts) if manager._browser else 0
    assert contexts == 0, f"仍有 {contexts} 个 context 未关闭"
    return f"已开会话 {stats['sessions_opened']} 个，全部关闭，存活 context={contexts}"


def main() -> int:
    tmp_dir = Path(tempfile.mkdtemp(prefix="training-step3-"))
    sample = _make_test_file(tmp_dir)
    httpd, base = _serve()
    manager = SessionManager()
    print(f"[环境] 样例站点 {base}，临时目录 {tmp_dir}\n")
    try:
        check("隐藏 file input / 同名按钮 / 异步控件 / Cookie 浮层",
              lambda: case_basic(manager, base, sample))
        check("iframe 内控件定位与操作", lambda: case_iframe(manager, base, sample))
        check("页面跳转与旧选择器失效", lambda: case_navigation(manager, base))
        check("新标签页接管", lambda: case_new_tab(manager, base))
        check("open shadow root 穿透", lambda: case_shadow(manager, base, sample))
        check("closed shadow root 明确报因", lambda: case_closed_shadow(manager, base))
        check("下载事件与落盘", lambda: case_download(manager, base, tmp_dir))
        check("连续无进展中止", lambda: case_no_progress(manager, base))
        check("非浏览器条件被拒绝", lambda: case_unsupported_condition(manager, base))
        check("会话与上下文清理", lambda: case_cleanup(manager))
    finally:
        manager.close()
        httpd.shutdown()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过；manager 已关闭: {not manager.is_started}")
    if passed != total:
        print("[失败项]")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  - {name}: {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

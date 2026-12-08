"""T10 回归：缺提交控件时的「启动传输」点击与规划证据落盘（F-08-03/04/05/06）。

背景（R3 实测）：T09 修好选择器后，grosfichiers 与 wdho.ru 的文件框都能正常写入，
但站点**不会因为选中文件就开始传**——grosfichiers 停在第二步等「Poursuivre」，
wdho.ru 停在上传页等「Начать загрузку」。旧逻辑里没有 submit 控件就只写一个
`NO_SUBMIT_CONTROL` 标记然后干等链接超时（30/60s 后判 `LINK_NOT_FOUND`）。
同一批扫描还发现两处问题：提交候选会选中 GDPR 同意按钮（largefile 的
`#rgpd_ok_btn`），而规划期的判断只存在内存里，批量跑完无法追溯。

覆盖：

1. 文件框 + 「Poursuivre」按钮 → 计划里补一步 click，且指向该按钮；
2. 文件框 + 只有「Accept cookies」（且就在文件框旁边）→ 不点；
3. 文件框 + 没有任何按钮 → 不点（回归，保持 `NO_SUBMIT_CONTROL`）；
4. `submit_missing` / `submit_strategy` / `selector_stability` 出现在 run_summary；
5. 对话框里的「Continue」→ 不点（F-08-05）；
6. 导航超时按 3 倍超时重试一次并记 `nav_retry`；默认 nav_timeout 保持 12s。

运行：python -m training.tests.check_t10
全部本地执行：只连 127.0.0.1 的临时 HTTP 服务，不联网、不访问公网站点、不调用模型。
"""

from __future__ import annotations

import http.server
import sys
import tempfile
import threading
import time
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training import store
from training.analyzer import plan_upload, planning_evidence
from training.browser import SessionManager, _should_retry_nav
from training.config import CONFIG, set_output_dir
from training.train import train_one

RESULTS: list[tuple[str, bool, str]] = []

FIXTURES = {
    # 1) 法文站点形态：选完文件还要点一次「Poursuivre」（不在 submit 关键词里）
    "/poursuivre.html": """<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<title>Poursuivre</title></head><body>
<h1>Envoyer un fichier</h1>
<form><input type="file" name="fichier"></form>
<div id="panel">
  <input type="file" name="fichier2" aria-label="fichier a envoyer">
  <button id="go">Poursuivre</button>
</div>
</body></html>""",
    # 2) cookie 按钮紧挨着文件框（near_file 为真），只能靠文案排除
    "/cookies-only.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Cookies only</title></head><body>
<h1>Send a file</h1>
<div class="upload-box">
  <input type="file" name="f">
  <div class="cookie-consent"><button>Accept cookies</button></div>
</div>
</body></html>""",
    # 3) 什么都没有，回归：不许凭空造一个点击
    "/no-submit.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>No submit</title></head><body>
<h1>Send a file</h1>
<form><input type="file" name="f"></form>
</body></html>""",
    # 4) 对话框里的「Continue」：文案命中 submit 关键词，但位置不该点
    "/dialog-continue.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Dialog continue</title></head><body>
<h1>Send a file</h1>
<div class="upload-box">
  <input type="file" name="f">
  <div role="dialog" aria-label="notice"><p>Read this</p><button>Continue</button></div>
</div>
</body></html>""",
    # 5) T13c：法语 GDPR 横幅——文案只有「Continue」，唯一的同意信号在 id 里
    #    （R6 批 2：largefile 的提交步骤就是这么点到 #rgpd_ok_btn 的）
    "/rgpd-continue.html": """<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<title>RGPD</title></head><body>
<h1>Envoyer un fichier</h1>
<div class="upload-box">
  <input type="file" name="f">
  <div id="rgpd_banner"><p>Ce site utilise des cookies.</p>
    <button id="rgpd_ok_btn">Continue</button></div>
</div>
</body></html>""",
    "/empty.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Empty</title></head><body><p>ok</p></body></html>""",
}


class _Handler(http.server.BaseHTTPRequestHandler):
    first_hit = True

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/slow-first":
            # 第一次故意超时，用来验证「重试一次」而不是把默认超时调大
            if _Handler.first_hit:
                _Handler.first_hit = False
                time.sleep(1.5)
            path = "/empty.html"
        body = FIXTURES.get(path)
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


class _Env:
    """临时输出目录 + CONFIG 还原（run_summary 用例要落库落盘）。"""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t10-")
        self.root = Path(self.tmp.name)
        self.old = dict(CONFIG)

    def __enter__(self):
        set_output_dir(self.root)
        store.init_db(backup_history=False)
        (self.root / "plans").mkdir(parents=True, exist_ok=True)
        return self

    def __exit__(self, *exc):
        CONFIG.clear()
        CONFIG.update(self.old)
        self.tmp.cleanup()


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
        return outcome
    finally:
        session.close()


def _clicks(outcome) -> list:
    assert outcome.seq is not None, f"没有生成计划: {outcome.skip_reason} {outcome.rule_error}"
    return [s for s in outcome.seq.steps if s.action == "click"]


def case_start_button_clicked(manager, base) -> str:
    outcome = _plan(manager, base, "/poursuivre.html")
    clicks = _clicks(outcome)
    assert len(clicks) == 1, [c.selector for c in clicks]
    selector = clicks[0].selector
    assert "#go" in selector, f"没点「Poursuivre」: {selector}"
    assert outcome.details.get("submit_strategy") == "click_start", outcome.details
    assert outcome.details.get("submit_missing", "") == "", outcome.details
    # 顺序必须是 先选文件、再点启动、最后取链
    actions = [s.action for s in outcome.seq.steps]
    assert actions.index("upload_file") < actions.index("click") < actions.index("extract_link"), actions
    return f"补上启动点击 {selector}，策略={outcome.details['submit_strategy']}"


def case_cookie_button_not_clicked(manager, base) -> str:
    outcome = _plan(manager, base, "/cookies-only.html")
    clicks = _clicks(outcome)
    assert not clicks, [c.selector for c in clicks]
    assert outcome.details.get("submit_missing") == "NO_SUBMIT_CONTROL", outcome.details
    assert outcome.details.get("submit_strategy") == "none", outcome.details
    return "只在文件框旁的「Accept cookies」没有被点"


def case_no_button_no_click(manager, base) -> str:
    outcome = _plan(manager, base, "/no-submit.html")
    clicks = _clicks(outcome)
    assert not clicks, [c.selector for c in clicks]
    assert outcome.details.get("submit_missing") == "NO_SUBMIT_CONTROL", outcome.details
    return "没有按钮 → 不点（回归保持）"


def case_run_summary_has_submit_fields(manager, base) -> str:
    with _Env() as env:
        service = {"url": base + "/no-submit.html", "domain": "127.0.0.1", "source_row": 0}
        result = train_one(manager, service, env.root / "plans", store, plan_rounds=1)
        planning = result.get("planning") or {}
        assert planning, f"结果里没有 planning 段: {sorted(result)}"
        assert planning.get("submit_missing") == "NO_SUBMIT_CONTROL", planning
        assert planning.get("submit_strategy") == "none", planning
        assert "selector_stability" in planning, planning
        assert "nav_retry" in planning and "nav_attempts" in planning, planning
        assert result["status"] == "planned", result["status"]
        return "run_summary.planning 含 submit_missing/submit_strategy/selector_stability/nav_*"


def case_dialog_continue_not_clicked(manager, base) -> str:
    outcome = _plan(manager, base, "/dialog-continue.html")
    clicks = _clicks(outcome)
    assert not clicks, f"点到了对话框按钮: {[c.selector for c in clicks]}"
    assert outcome.details.get("submit_missing") == "NO_SUBMIT_CONTROL", outcome.details
    return "对话框里的「Continue」没被当成提交"


def case_rgpd_consent_not_submit(manager, base) -> str:
    """T13c：`#rgpd_ok_btn` + 「Continue」不能是 submit，也不能是 start。

    这是 R6 批 2 的真实形态：文案「Continue」命中 submit 关键词，横幅是普通 div
    （不是 `<dialog>`，也没有 cookie/consent 字样），唯一的同意信号在 id 的 `rgpd` 里。
    两个层面都要拦：JS 侧 `sbInDialog` 认出 rgpd（→ in_dialog），Python 侧
    `_is_consent` 把 id/name 一起比对（哪怕 in_dialog 漏了也拦得住）。
    """
    from training.analyzer import _pick_start_button, _pick_submit
    from training.browser import ControlInfo, PageSnapshot
    from training.plan_validator import CandidateSet

    # ---- 1) 真实页面：JS 侧要认出 rgpd ----
    url = base + "/rgpd-continue.html"
    session = manager.open(url)
    try:
        snapshot = session.observe(settle=True)
        rgpd = [c for c in snapshot.controls if "rgpd" in (c.id or "")]
        assert rgpd, "页面里没采到 rgpd 按钮"
        assert rgpd[0].extra.get("in_dialog") is True, \
            f"sbInDialog 没认出 rgpd（正则漏了）：{rgpd[0].extra.get('in_dialog')}"
        candidates = CandidateSet.from_snapshot(snapshot)
        button = candidates.by_selector(rgpd[0].selector)
        assert button is not None and "submit" in button.roles, \
            f"用例失效：rgpd 按钮没有被分到 submit 角色 {getattr(button, 'roles', None)}"
        assert _pick_submit(candidates) is None, "rgpd 按钮被选为 submit"
        files = candidates.file_inputs()
        assert files, "页面里有文件框，用例失效"
        assert _pick_start_button(candidates, file_input=files[0].control) is None, \
            "rgpd 按钮被选为 start"
    finally:
        session.close()

    # ---- 2) 兜底：就算 in_dialog 为假（旧快照/正则没命中），id 也要能拦住 ----
    stale = ControlInfo(
        tag="button", control_type="button", selector="#rgpd_ok_btn", id="rgpd_ok_btn",
        text="Continue", unique=True, extra={"near_file": True, "in_dialog": False},
    )
    stale_set = CandidateSet.from_snapshot(
        PageSnapshot(url=url, title="RGPD", controls=[stale])
    )
    assert _pick_submit(stale_set) is None, "in_dialog 为假时 rgpd 按钮仍被选为 submit"

    # ---- 3) 整条计划：不许出现点击 ----
    outcome = _plan(manager, base, "/rgpd-continue.html")
    clicks = _clicks(outcome)
    assert not clicks, f"点到了 GDPR 同意按钮: {[c.selector for c in clicks]}"
    assert outcome.details.get("submit_missing") == "NO_SUBMIT_CONTROL", outcome.details
    assert outcome.details.get("submit_strategy") == "none", outcome.details
    return "rgpd 同意按钮（文案 Continue、无 dialog）→ in_dialog 命中 + id 兜底 + 计划无点击"


def case_nav_retry_once(manager, base) -> str:
    assert CONFIG["nav_timeout_ms"] == 12000, f"默认导航超时被改动: {CONFIG['nav_timeout_ms']}"
    assert _should_retry_nav("TimeoutError: Page.goto: Timeout 300ms exceeded."), "超时未判为可重试"
    assert _should_retry_nav("Error: net::ERR_CONNECTION_CLOSED"), "网络错误未判为可重试"
    assert not _should_retry_nav("Error: Target page, context or browser has been closed"), \
        "关闭类错误不该重试"
    assert not _should_retry_nav("Error: net::ERR_CERT_AUTHORITY_INVALID at https://x.test/"), \
        "证书错误重试也不会好，不该重试"

    session = manager.open(base + "/slow-first", timeout_ms=300)
    try:
        assert session.error == "", f"重试后仍失败: {session.error}"
        assert session.nav_retry is True, "重试过但没记 nav_retry"
        assert session.nav_attempts == 2, session.nav_attempts
        assert session.last_status == 200, session.last_status
    finally:
        session.close()
    return "首次 300ms 超时 → 3× 重试成功，nav_retry=True、nav_attempts=2"


def main() -> int:
    with _Server() as server, SessionManager() as manager:
        base = server.base
        check("F-08-03 启动按钮补点击", lambda: case_start_button_clicked(manager, base))
        check("F-08-05 cookie 按钮不点", lambda: case_cookie_button_not_clicked(manager, base))
        check("F-08-03 无按钮不点（回归）", lambda: case_no_button_no_click(manager, base))
        check("F-08-04 run_summary 带 submit 字段",
              lambda: case_run_summary_has_submit_fields(manager, base))
        check("F-08-05 对话框按钮不点", lambda: case_dialog_continue_not_clicked(manager, base))
        check("T13c rgpd 同意按钮不进 submit/start",
              lambda: case_rgpd_consent_not_submit(manager, base))
        check("F-08-06 导航超时重试一次", lambda: case_nav_retry_once(manager, base))
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

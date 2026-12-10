"""T23 回归（R7 补跑 11 站前）：高熵 token、可选密码、adjudicated 导出。

R7 补跑（13 站）暴露的三类工具问题：

1. **F-R7-11 文章 slug 冒充分享链接**：``/how-to/send-files-quickly-between-devices``、
   ``/send-files``、``/file-share-online-without-login``、``/file-too-big-for-email``
   都被旧规则（末段 ≥6 位 ``[A-Za-z0-9_-]``）当成 token；``/download/FileSenderSetup.exe``
   命中下载端点也被放行。文章正文里的 ``login required`` 还把 policy 带成 requires_auth。
2. **F-R7-12 可选密码/cookie 横幅被当登录**：``share2file`` 的「Set a password (optional)」
   和 ``upload.my`` 的 cookie 横幅触发 AUTH_REQUIRED，已成功的上传与现成链接被丢掉。
3. **F-R7-13 人工复核留痕丢失**：``detail.adjudicated`` 只在 checkpoint 里，eval.json 看不到。

覆盖（全部本地 fixture，不联网）：

1. 高熵 token 判据：8 位含数字才算、6 位/纯数字/词典 slug 不算；
2. 四种硬证据：token / 文件名 / 显式参数 / 高熵路径段，时间戳参数不算；
3. 四个真实 slug + ``/download/*.exe`` 被排除规则拒绝；
4. 整页采集：slug 不进候选，高熵链接仍保留；
5. 可选密码页不算登录，仍能取链；
6. cookie 横幅里的密码框不算登录；
7. 真登录（标题 + 密码框 / dialog）仍判 AUTH_REQUIRED；
8. policy 不因正文营销词改判（无显式控件时保持 unknown）；
9. ``adjudicated`` 写进 eval.json；
10. 无 ``adjudicated`` 时不写 key（字段不污染旧批次）。

运行：python -m training.tests.check_t23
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

from training.browser import SessionManager
from training.executor import (
    TestFile,
    _exclusion_reason,
    _strong_signal,
    classify_storage_policy,
    detect_login_modal,
    extract_share_links,
    page_signals,
)
from training.link_policy import is_high_entropy_token, share_token_evidence
from training.tests.check_t11 import check, RESULTS  # noqa: E402

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
EXPORT = SCRIPTS / "export_eval.py"

BAD_SLUGS = (
    "https://x.test/how-to/send-files-quickly-between-devices",
    "https://x.test/send-files",
    "https://x.test/file-share-online-without-login",
    "https://x.test/file-too-big-for-email",
    "https://x.test/download/FileSenderSetup.exe",
)

FIXTURES = {
    "/slugs.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Free file sharing</title></head><body>
<h1>File share online without login</h1>
<a href="/how-to/send-files-quickly-between-devices">How to send files</a>
<a href="/send-files">Send files</a>
<a href="/file-too-big-for-email">File too big for email</a>
<a href="/download/FileSenderSetup.exe">Download app</a>
<a href="/s/AbC123xY">Copy link</a>
</body></html>""",
    "/optional-password.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Your link is ready</title></head><body>
<h1>Upload successful</h1>
<input id="f" type="file">
<label for="pw">Set a password (optional)</label>
<input id="pw" type="password" name="pw">
<a href="/s/AbC123xY">Copy link</a>
</body></html>""",
    "/cookie-password.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Share</title></head><body>
<div class="cookie-consent" role="dialog">
  <p>We use cookies. Manage preferences.</p>
  <input type="password" name="prefs" placeholder="Cookie preference">
</div>
<input id="f" type="file">
<a href="/s/AbC123xY">Copy link</a>
</body></html>""",
    "/real-login.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Login required</title></head><body>
<input id="f" type="file">
<form><label>Username</label><input name="user">
<input type="password" name="pw" placeholder="Password"></form>
<a href="/s/AbC123xY">Copy link</a>
</body></html>""",
    "/login-dialog.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Upload</title></head><body>
<input id="f" type="file"><button id="go">Upload</button>
<script>
document.getElementById('go').addEventListener('click', function () {
  const d = document.createElement('div');
  d.setAttribute('role', 'dialog');
  d.innerHTML = '<h2>Sign In to Upload</h2><button>Sign In</button>';
  document.body.appendChild(d);
});
</script>
</body></html>""",
    "/article-body.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>How to share files</title></head><body>
<h1>Offline file transfer guide</h1>
<p>Login required to use the desktop app. Upgrade to pro to upload larger files.
Sender must stay online during the transfer. Verify you are human to continue.</p>
<a href="/s/AbC123xY">Copy link</a>
</body></html>""",
}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        body = FIXTURES.get(path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class _Server:
    def __enter__(self):
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        return False


def _tf(tmp: Path) -> TestFile:
    path = tmp / "probe_train_A_20261207.txt"
    path.write_bytes(b"probe" * 410)
    return TestFile(path=str(path), filename=path.name, size_bytes=path.stat().st_size,
                    sha256="0" * 64, token="", generated=False)


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=180)


# --------------------------------------------------------------------------- #
# F-R7-11 链接判据
# --------------------------------------------------------------------------- #
def case_high_entropy_token() -> str:
    assert is_high_entropy_token("AbC123xY"), "8 位大小写+数字应算高熵"
    assert is_high_entropy_token("JkKSs9GHxWmI0PDyZjhuOMURp3VdNa")
    for bad in ("AbC123", "338754", "send-files-quickly-between-devices",
                "file-too-big-for-email", "sendfiles", ""):
        assert not is_high_entropy_token(bad), bad
    return "≥8 位含字母+数字且非词典 slug 才算高熵；6 位/纯数字/连写 slug 都不算"


def case_mixed_case_token() -> str:
    """T23b：真站 token 可以全字母，只要 ≥10 位且大小写混合。"""
    for good in ("hnpVwMwmYA", "spUtF0H9tF", "AbC123xY"):
        assert is_high_entropy_token(good), good
    for bad in ("send-files-quickly-between-devices", "338754", "FileSenderSetup",
                "AbC123", "sendfiles"):
        assert not is_high_entropy_token(bad), bad
    return ("hnpVwMwmYA / spUtF0H9tF / AbC123xY=True；"
            "文章 slug / 纯数字 / FileSenderSetup / 6 位短码仍 False")


def case_transientfiles_evidence() -> str:
    """T23b：R7 补跑 L3-T 站 transientfiles.com 的分享链接必须给正例。"""
    url = "https://transientfiles.com/f/hnpVwMwmYA#file-link"
    ev = share_token_evidence(url, filename="probe_train_A_20261207.txt")
    assert ev["ok"] and ev["kind"] == "path_token", ev
    assert _strong_signal(url, token="", filename="", source="page_url"), url
    assert not _exclusion_reason(url, "https://transientfiles.com/"), url
    return "transientfiles.com/f/hnpVwMwmYA#... → path_token 正例（旧规则会误拒）"


def case_token_evidence_sources() -> str:
    good = (
        ("https://x.test/JkKSs9GHxWmI0PDyZjhuOMURp3VdNa", {}, "path_token"),
        ("https://x.test/dl/AbC123xY", {}, "path_token"),
        ("https://x.test/s/x?token=AbC123xY", {}, "explicit_param"),
        ("https://x.test/s/x?path=JkKSs9GHxWmI0PDyZjhuOMURp3VdNa", {}, "explicit_param"),
        ("https://x.test/s/probe12", {"token": "probe12"}, "test_token"),
        ("https://x.test/probe_train_A_20261207.txt", {}, "filename"),
    )
    for url, kw, kind in good:
        ev = share_token_evidence(url, filename="probe_train_A_20261207.txt", **kw)
        assert ev["ok"] and ev["kind"] == kind, (url, ev)
    for bad in ("https://x.test/s/x?e=1796842495", "https://x.test/s/x?f=338754",
                "https://x.test/send-files", "https://x.test/download/FileSenderSetup.exe"):
        ev = share_token_evidence(bad, filename="probe_train_A_20261207.txt")
        assert not ev["ok"], (bad, ev)
    return "硬证据四种（token/文件名/显式参数/高熵路径段）；时间戳与数字序号参数不算"


def case_slugs_rejected() -> str:
    for url in BAD_SLUGS:
        reason = _exclusion_reason(url, "https://x.test/")
        assert reason, url
        assert not _strong_signal(url, token="", filename="", source="anchor"), url
    # 含高熵 token 的文章地址仍可用：slug 本身不算证据，但真 token 算
    good = "https://x.test/how-to/AbC123xY"
    assert not _exclusion_reason(good, "https://x.test/"), good
    assert _strong_signal(good, token="", filename="", source="anchor"), good
    return "四个真实 slug + /download/*.exe 全拒；带高熵 token 的文章地址仍保留"


def case_extract_share_links(manager, base) -> str:
    session = manager.open(base + "/slugs.html")
    try:
        candidates, rejected = extract_share_links(
            session, entry_url="https://entry.test/",
            filename="probe_train_A_20261207.txt",
        )
        urls = [c.url for c in candidates]
        assert not any("send-files" in u or "FileSenderSetup.exe" in u for u in urls), urls
        assert any(u.rstrip("/").endswith("/s/AbC123xY") for u in urls), urls
        reasons = " ".join(str(r.get("reason") or "") for r in rejected)
        assert "slug" in reasons and "安装包" in reasons, reasons
    finally:
        session.close()
    return "整页采集：文章 slug/安装包被拒且理由可查，/s/AbC123xY 仍入选"


# --------------------------------------------------------------------------- #
# F-R7-12 登录判据
# --------------------------------------------------------------------------- #
def case_optional_password(manager, base) -> str:
    url = base + "/optional-password.html"
    session = manager.open(url)
    try:
        modal = detect_login_modal(session)
        assert not modal.get("found"), modal
        assert modal.get("optional_password"), modal
        snapshot = session.observe(settle=True)
        signals = page_signals(session, snapshot)
        assert signals.get("password") and not signals.get("auth_password"), signals
        policy, code, _ = classify_storage_policy(signals)
        assert not code, (policy, code)
        candidates, _ = extract_share_links(
            session, entry_url="https://entry.test/",
            filename="probe_train_A_20261207.txt",
        )
        assert any(c.url.rstrip("/").endswith("/s/AbC123xY") for c in candidates), \
            [c.url for c in candidates]
    finally:
        session.close()
    return "「Set a password (optional)」不算登录，policy 不判 AUTH，链接照常取到"


def case_cookie_banner(manager, base) -> str:
    session = manager.open(base + "/cookie-password.html")
    try:
        modal = detect_login_modal(session)
        assert not modal.get("found"), modal
        assert modal.get("cookie_banner"), modal
        snapshot = session.observe(settle=True)
        signals = page_signals(session, snapshot)
        assert not signals.get("auth_password"), signals
    finally:
        session.close()
    return "cookie 横幅里的密码框不算登录，auth_password=false"


def case_real_login(manager, base) -> str:
    for page in ("/real-login.html", "/login-dialog.html"):
        session = manager.open(base + page)
        try:
            if page.endswith("login-dialog.html"):
                session.act("click", "#go")   # 弹窗是点 Upload 后才出现的
            modal = detect_login_modal(session)
            assert modal.get("found"), (page, modal)
            snapshot = session.observe(settle=True)
            signals = page_signals(session, snapshot)
            policy, code, _ = classify_storage_policy(signals)
            assert policy == "requires_auth" and code == "AUTH_REQUIRED", (page, policy, code)
        finally:
            session.close()
    return "标题+用户名/密码框、可见登录 dialog 仍判 AUTH_REQUIRED"


def case_policy_explicit_only(manager, base) -> str:
    session = manager.open(base + "/article-body.html")
    try:
        snapshot = session.observe(settle=True)
        signals = page_signals(session, snapshot)
        assert "login required" in signals["text"], signals["text"]
        assert "upgrade to pro" in signals["text"], signals["text"]
        assert not signals["explicit"]["auth_text"], signals["explicit"]
        assert not signals["explicit"]["paid_text"], signals["explicit"]
        policy, code, _ = classify_storage_policy(signals)
        assert policy == "unknown" and not code, (policy, code)
    finally:
        session.close()
    return "正文里的 login required / upgrade to pro 不改判 policy（仍 unknown）"


# --------------------------------------------------------------------------- #
# F-R7-13 导出
# --------------------------------------------------------------------------- #
def _export_case(root: Path, *, adjudicated: str) -> dict:
    cp = root / "batch_checkpoint.json"
    item = {
        "source_row": 6, "entry_url": "https://adj.test", "domain": "adj.test",
        "status": "failed", "error_code": "TOOL",
        "detail": {"level": "TOOL", "reason": "SHARE_LINK_NOT_VERIFIED",
                   "evidence_dir": str(root / "ev" / "adj.test")},
        "updated_at": "2026-12-10T14:00:00",
    }
    if adjudicated:
        item["detail"]["adjudicated"] = adjudicated
        item["detail"]["note"] = "按截图改判"
    cp.write_text(json.dumps({"batch_id": "batch_t23", "head": "31089af", "mode": "full",
                              "updated_at": item["updated_at"], "items": [item]},
                             ensure_ascii=False), encoding="utf-8")
    (root / "ev" / "adj.test").mkdir(parents=True, exist_ok=True)
    proc = _run([sys.executable, str(EXPORT), "--checkpoint", str(cp),
                 "--out-dir", str(root), "--expect-rows", "1",
                 "--baseline", "B4", "--head", "31089af", "--exit-ip", "1.2.3.4"])
    assert proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")
    return json.loads((root / "eval.json").read_text(encoding="utf-8"))


def case_export_adjudicated() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        payload = _export_case(root, adjudicated="T22-retest2 人工复核（截图/curl 证据）")
        site = payload["sites"][0]
        assert site["adjudicated"] == "T22-retest2 人工复核（截图/curl 证据）", site
        assert "按截图改判" in site["note"], site
        # checkpoint 侧原字段仍在（导出只读，不改输入）
        cp = json.loads((root / "batch_checkpoint.json").read_text(encoding="utf-8"))
        assert cp["items"][0]["detail"]["adjudicated"], cp
    return "detail.adjudicated 原样进 eval.json，checkpoint 侧字段保留"


def case_export_without_adjudicated() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        payload = _export_case(Path(tmp), adjudicated="")
        site = payload["sites"][0]
        assert "adjudicated" not in site, site
    return "未复核的旧批次不写 adjudicated key"


def main() -> int:
    with _Server() as server, SessionManager() as manager, tempfile.TemporaryDirectory() as tmp:
        tf = _tf(Path(tmp))  # noqa: F841 - 供后续扩展复用；当前用例按文件名比对
        base = server.base
        check("T23 高熵 token 判据", case_high_entropy_token)
        check("T23b 大小写混合 token", case_mixed_case_token)
        check("T23b transientfiles 正例", case_transientfiles_evidence)
        check("T23 四种硬证据", case_token_evidence_sources)
        check("T23 文章 slug/安装包被拒", case_slugs_rejected)
        check("T23 整页采集过滤 slug", lambda: case_extract_share_links(manager, base))
        check("T23 可选密码不算登录", lambda: case_optional_password(manager, base))
        check("T23 cookie 横幅不算登录", lambda: case_cookie_banner(manager, base))
        check("T23 真登录仍判 AUTH_REQUIRED", lambda: case_real_login(manager, base))
        check("T23 policy 只认显式信号", lambda: case_policy_explicit_only(manager, base))
        check("T23 导出 adjudicated", case_export_adjudicated)
        check("T23 未复核不写 key", case_export_without_adjudicated)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

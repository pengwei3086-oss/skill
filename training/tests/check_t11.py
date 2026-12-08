"""T11 回归：分享页失败的三种归因 + 登录模态阻断（F-08-11 / F-08-09）。

背景（R4 实测）：

- uploadf 上传成功、分享页也真的能打开，但工具把「HTTP 0 / 不可达」直接判成
  `SHARE_LINK_NOT_VERIFIED`，等于把**我们这边的网络抖动**算到站点头上；
- comfyfile 选完文件弹出 "Sign In to Upload"，执行器仍按原计划点击，最后报成
  `TIMEOUT`——blocked 被写成 failed。

覆盖：

1. 分享页 404 → `link_state=dead`，错误码 `SHARE_LINK_DEAD`；
2. 分享页 500 → `link_state=env_anomaly`（T13 起 5xx 归环境，不再判死）；
3. 分享页 429 → 同样 `env_anomaly`（限流是临时的，重试一次）；
4. 分享页 403 → `link_state=unverified`（按页面证据，不直接判死）；
5. 分享页 200 且含文件名/下载入口 → `link_state=ok`；
6. 分享页 200 但没有文件名也没有下载入口 → `link_state=unverified`；
7. 分享页无响应（超时）→ 自动重试一次 → `attempts=2`、`env_flaky=True`、
   `link_state=env_anomaly`，**不判链接失效**；总预算不足时只试一次并记 `budget_exhausted`；
   `share_probe_summary` 必须带 `probe_elapsed` / `probe_budget_s`（run_summary 直接读）；
8. 上传流程中点击后弹出登录模态 → 执行在此中断、`error_code=AUTH_REQUIRED`、
   不再继续后续步骤；
9. 页面上直接有可见密码框 → 同样 `AUTH_REQUIRED`；
10. 只有导航栏「Sign in」链接（无对话框、无密码框）→ 不误报，正常完成。

运行：python -m training.tests.check_t11
全部本地执行：只连 127.0.0.1 的临时 HTTP 服务，不联网、不调用模型。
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
from training.analyzer import plan_upload
from training.browser import SessionManager
from training.config import CONFIG, set_output_dir
from training.executor import (
    TestFile,
    execute_sequence,
    share_probe_summary,
    train_upload,
    verify_share_link,
)

RESULTS: list[tuple[str, bool, str]] = []
FILENAME = "probe_t11_upload.txt"
TOKEN = "t11token0123456789"
BODY = ("B-line-" + "y" * 40 + "\n") * 40

PAGES = {
    # 分享页正常：有文件名 + 下载链接
    "/share/ok": (
        f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>Download</title></head><body>"
        f"<h1>{FILENAME}</h1><p>token: {TOKEN}</p>"
        f"<a href='/files/{FILENAME}'>Download file</a></body></html>"
    ),
    # 200 但看不到文件名/入口
    "/share/none": "<!DOCTYPE html><html><body><h1>Nothing here</h1></body></html>",
    # 上传页：点击后弹出登录模态
    "/upload/modal": """<!DOCTYPE html><html><head><meta charset='utf-8'><title>Upload</title></head><body>
<h1>Send a file</h1>
<form><input type="file" name="f"><button type="submit" id="go">Upload</button></form>
<script>
document.getElementById('go').addEventListener('click', function (e) {
  e.preventDefault();
  var d = document.createElement('div');
  d.setAttribute('role', 'dialog');
  d.innerHTML = '<h2>Sign In to Upload</h2><p>Creating a free account is required to upload files.</p>' +
                '<button>Cancel</button><button>Sign In</button><button>Create Account</button>';
  document.body.appendChild(d);
});
</script>
</body></html>""",
    # 上传页：加载即有可见密码框
    "/upload/password": """<!DOCTYPE html><html><head><meta charset='utf-8'><title>Login required</title></head>
<body><h1>Upload</h1>
<form><input type="file" name="f"><input type="password" name="pw" placeholder="Password"></form>
</body></html>""",
    # 上传页：只有导航栏 Sign in 链接，没有对话框/密码框
    "/upload/plain": """<!DOCTYPE html><html><head><meta charset='utf-8'><title>Upload</title></head><body>
<nav><a href="/login">Sign in</a></nav>
<h1>Send a file</h1>
<form><input type="file" name="f"><button type="submit" id="go">Upload</button></form>
</body></html>""",
    "/files/" + FILENAME: BODY,
}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/share/404":
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"gone")
            return
        if path in ("/share/500", "/share/503"):
            self.send_response(int(path.rsplit("/", 1)[-1]))
            self.end_headers()
            self.wfile.write(b"boom")
            return
        if path == "/share/429":
            self.send_response(429)
            self.send_header("Retry-After", "1")
            self.end_headers()
            self.wfile.write(b"slow down")
            return
        if path == "/share/403":
            body = f"<html><body><h1>{FILENAME}</h1><p>access denied by cdn</p></body></html>"
            data = body.encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/share/410":
            self.send_response(410)
            self.end_headers()
            self.wfile.write(b"expired")
            return
        if path == "/share/hang":
            # 只接连接不回包：制造 HTTP 0（超时）而不是 4xx
            time.sleep(6)
            return
        body = PAGES.get(path)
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
        self.httpd.daemon_threads = True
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
    """临时输出目录 + 临时测试文件 + CONFIG 还原。"""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t11-")
        self.root = Path(self.tmp.name)
        self.old = dict(CONFIG)

    def __enter__(self):
        set_output_dir(self.root)
        store.init_db(backup_history=False)
        path = self.root / FILENAME
        path.write_text(BODY, encoding="utf-8")
        self.test_file = path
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


def _tf(env: _Env, base: str) -> TestFile:
    return TestFile(
        path=str(env.test_file), filename=FILENAME,
        size_bytes=len(BODY.encode("utf-8")),
        sha256="0" * 64, token=TOKEN, generated=True,
    )


def _probe(manager, env, base, page: str, timeout_ms: int = 1500,
           budget_s: float = 60.0) -> dict:
    return verify_share_link(
        manager, base + page, test_file=_tf(env, base), entry_url=base + "/upload/plain",
        timeout_ms=timeout_ms, budget_s=budget_s,
    )


def _upload(manager, env, base, page: str):
    """用规则规划器生成计划并执行，返回 (outcome, execution)。"""
    url = base + page
    session = manager.open(url)
    try:
        snapshot = session.observe(settle=True)
        outcome = plan_upload(site_url=url, domain="127.0.0.1", snapshot=snapshot, session=session)
        assert outcome.seq is not None, outcome.skip_reason or outcome.rule_error
        # 测试里不需要等满 30s 的提交确认：把每步超时压到 1.5s，只看行为是否停对
        for step in outcome.seq.steps:
            step.timeout_ms = min(int(step.timeout_ms or 0), 1500)
        variables = {
            "ENTRY_URL": url, "TEST_FILE": str(env.test_file),
            "ORIGINAL_SHA256": "0" * 64, "DOWNLOAD_DIR": str(env.root / "dl"),
            "RUN_ID": "run_t11", "SERVICE_ID": "srv_t11", "ARTIFACT_ID": "",
        }
        execution = execute_sequence(
            outcome.seq, variables, session, entry_url=url,
            test_file=_tf(env, base), evidence_dir=env.root / "evidence" / page.strip("/").replace("/", "_"),
            run_id="run_t11",
        )
        return outcome, execution
    finally:
        session.close()


def case_share_404_dead(manager) -> str:
    with _Env() as env:
        r = _probe(manager, env, BASE, "/share/404")
        assert r["status"] == 404, r["status"]
        assert r["link_state"] == "dead", r["link_state"]
        assert r["attempts"] == 1, r["attempts"]
        assert not r["env_flaky"], r["env_flaky"]
        return "404 → link_state=dead，不重试"


def case_share_500_env(manager) -> str:
    with _Env() as env:
        r = _probe(manager, env, BASE, "/share/500")
        assert r["status"] == 500, r["status"]
        assert r["attempts"] == 2, r["attempts"]
        assert r["env_flaky"] is True, r["env_flaky"]
        assert r["link_state"] == "env_anomaly", r["link_state"]
        assert "attempts" in r and r["probe_elapsed"] > 0, r.get("probe_elapsed")
        return f"500 → 重试 {r['attempts']} 次后 env_anomaly（T13：5xx 不判死）"


def case_share_429_env(manager) -> str:
    with _Env() as env:
        r = _probe(manager, env, BASE, "/share/429")
        assert r["status"] == 429, r["status"]
        assert r["attempts"] == 2, r["attempts"]
        assert r["env_flaky"] is True, r["env_flaky"]
        assert r["link_state"] == "env_anomaly", r["link_state"]
        return "429 → 限流按环境异常（重试 1 次，不判死）"


def case_share_403_unverified(manager) -> str:
    with _Env() as env:
        r = _probe(manager, env, BASE, "/share/403")
        assert r["status"] == 403, r["status"]
        assert r["link_state"] == "unverified", r["link_state"]
        assert r["attempts"] == 1, r["attempts"]
        assert not r["env_flaky"], r["env_flaky"]
        return "403 → unverified（不重试、不判死，按页面证据）"


def case_share_410_dead(manager) -> str:
    with _Env() as env:
        r = _probe(manager, env, BASE, "/share/410")
        assert r["status"] == 410, r["status"]
        assert r["link_state"] == "dead", r["link_state"]
        return "410 → link_state=dead（已删除/过期）"


def case_probe_budget(manager) -> str:
    with _Env() as env:
        started = time.time()
        r = _probe(manager, env, BASE, "/share/hang", timeout_ms=400, budget_s=1.2)
        elapsed = time.time() - started
        assert r["attempts"] == 1, r["attempts"]
        assert r["budget_exhausted"] is True, r["budget_exhausted"]
        assert r["link_state"] == "env_anomaly", r["link_state"]
        assert elapsed < 6, f"预算未生效: {elapsed:.1f}s"
        assert r["probe_elapsed"] <= 1.2 + 0.7, r["probe_elapsed"]
        return f"预算 1.2s 只试 1 次即停（{r['probe_elapsed']}s），记 budget_exhausted"


def case_share_ok(manager) -> str:
    with _Env() as env:
        r = _probe(manager, env, BASE, "/share/ok")
        assert r["status"] == 200, r["status"]
        assert r["filename_found"], r
        assert r["link_state"] == "ok", r["link_state"]
        return "200 + 文件名 → link_state=ok"


def case_share_unverified(manager) -> str:
    with _Env() as env:
        r = _probe(manager, env, BASE, "/share/none")
        assert r["status"] == 200, r["status"]
        assert r["link_state"] == "unverified", r["link_state"]
        return "200 但无文件名/入口 → unverified（仍是 SHARE_LINK_NOT_VERIFIED）"


def case_share_env_anomaly(manager) -> str:
    with _Env() as env:
        started = time.time()
        r = _probe(manager, env, BASE, "/share/hang", timeout_ms=400)
        elapsed = time.time() - started
        assert r["status"] == 0, r["status"]
        assert r["attempts"] == 2, r["attempts"]
        assert r["env_flaky"] is True, r["env_flaky"]
        assert r["link_state"] == "env_anomaly", r["link_state"]
        assert elapsed < 12, f"重试耗时异常: {elapsed:.1f}s"
        return f"无响应 → 重试 {r['attempts']} 次后 env_anomaly（未判死），耗时 {elapsed:.1f}s"


def case_share_probe_summary(manager) -> str:
    with _Env() as env:
        verification = _probe(manager, env, BASE, "/share/ok")
        probe = share_probe_summary(BASE + "/share/ok", verification)
        assert probe["http_status"] == 200, probe
        assert probe["link_state"] == "ok", probe
        assert probe["attempts"] == 1, probe
        assert probe["probe_elapsed"] > 0, probe
        assert probe["probe_budget_s"] > 0, probe
        assert probe["budget_exhausted"] is False, probe
        assert probe["checked_at"], probe
        return f"share_probe 带 probe_elapsed={probe['probe_elapsed']}s / budget={probe['probe_budget_s']}s"


def case_login_modal_after_click(manager) -> str:
    with _Env() as env:
        _, ex = _upload(manager, env, BASE, "/upload/modal")
        assert not ex.ok, "出现了登录模态却仍判成功"
        assert ex.error_code == "AUTH_REQUIRED", ex.error_code
        assert ex.login_modal.get("hits"), ex.login_modal
        actions = [s.action for s in ex.steps]
        assert "extract_link" not in actions, f"模态之后还继续执行了: {actions}"
        assert ex.steps[-1].action == "click", actions
        assert (env.root / "evidence" / "upload_modal" / "login-modal-step3.png").exists(), \
            "没有留登录模态截图"
        return f"停在第 {ex.steps[-1].step} 步 click，AUTH_REQUIRED，后续步骤未执行"


def case_login_password_field(manager) -> str:
    with _Env() as env:
        _, ex = _upload(manager, env, BASE, "/upload/password")
        assert not ex.ok, "页面有密码框却判成功"
        assert ex.error_code == "AUTH_REQUIRED", ex.error_code
        assert ex.login_modal.get("hits", [{}])[0].get("kind") == "password_input", ex.login_modal
        return f"可见密码框 → AUTH_REQUIRED（第 {ex.steps[-1].step} 步 {ex.steps[-1].action}）"


def case_nav_signin_not_modal(manager) -> str:
    with _Env() as env:
        _, ex = _upload(manager, env, BASE, "/upload/plain")
        assert ex.error_code != "AUTH_REQUIRED", f"导航栏 Sign in 被误判: {ex.error}"
        assert not ex.login_modal, ex.login_modal
        assert ex.ok, ex.error
        return "只有导航栏 Sign in → 不误报，流程正常"


def case_train_upload_blocked(manager) -> str:
    with _Env() as env:
        service = {"url": BASE + "/upload/modal", "domain": "127.0.0.1", "source_row": 0}
        result = train_upload(
            service, test_file=str(env.test_file), manager=manager, store=store,
            run_dir=env.root / "runs" / "r1", output_dir=env.root,
        )
        assert result["status"] == "blocked", (result["status"], result.get("error_code"), result.get("error"))
        assert result["error_code"] == "AUTH_REQUIRED", result["error_code"]
        assert result["storage_policy"] == "requires_auth", result["storage_policy"]
        assert result["login_modal"].get("found"), result["login_modal"]
        return "train_upload 判 blocked/AUTH_REQUIRED（不是 failed）"


BASE = ""


def main() -> int:
    global BASE
    with _Server() as server, SessionManager() as manager:
        BASE = server.base
        check("F-08-11 分享页 404 → 失效", lambda: case_share_404_dead(manager))
        check("T13 分享页 410 → 失效", lambda: case_share_410_dead(manager))
        check("T13 分享页 500 → 环境异常", lambda: case_share_500_env(manager))
        check("T13 分享页 429 → 环境异常", lambda: case_share_429_env(manager))
        check("T13 分享页 403 → unverified", lambda: case_share_403_unverified(manager))
        check("T13 探测预算耗尽 → 只试一次", lambda: case_probe_budget(manager))
        check("F-08-11 分享页 200 + 文件名 → ok", lambda: case_share_ok(manager))
        check("F-08-11 200 无内容 → unverified", lambda: case_share_unverified(manager))
        check("F-08-11 无响应 → 重试 + env_anomaly", lambda: case_share_env_anomaly(manager))
        check("T13 share_probe 带探测耗时/预算", lambda: case_share_probe_summary(manager))
        check("F-08-09 点击后弹登录模态 → 停", lambda: case_login_modal_after_click(manager))
        check("F-08-09 页面有密码框 → 停", lambda: case_login_password_field(manager))
        check("F-08-09 导航栏 Sign in 不误判", lambda: case_nav_signin_not_modal(manager))
        check("F-08-09 train_upload 判 blocked", lambda: case_train_upload_blocked(manager))
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

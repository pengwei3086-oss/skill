"""Step5 验收自测：执行器、分享链接提取、上传训练、阻断分类。

覆盖 todo_training.md Step5 的验收点：

1. 执行器按动作分发，执行前检查参数/定位，执行后校验 expected，记录每步耗时；
2. 生成/加载测试文件并记录字节数与 SHA-256；
3. 选择文件、点击提交、等待服务端完成、提取分享链接（相对路径/只读框，排除广告与帮助链接）；
4. 新上下文复核分享链接，链接可达只算中间结果；
5. 记录实际上传过程与控件名，写 runs / artifacts / observations 与证据文件；
6. 需要账号/验证码/付费/P2P 的流程分类记录，不误报成功、不中断整批；
7. 导出的上传次序表可被通用执行器直接执行（含 CLI --plan）。

运行（项目根目录）：

    python -m training.tests.check_executor

不联网：样例站点由本地 HTTP 服务提供，且真的接收并保存上传字节。
"""

from __future__ import annotations

import json
import sys
import tempfile
import traceback
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training import store
from training.browser import SessionManager
from training.config import CONFIG, set_output_dir
from training.errors import ActionValidationError, PlanValidationError
from training.executor import (
    _find_download_entry,
    _verify_expected,
    classify_storage_policy,
    execute_sequence,
    extract_share_links,
    load_test_file,
    make_test_file,
    page_signals,
    resolve_candidate,
    train_upload,
    verify_share_link,
)
from training.models import Condition, OperationSequence, OperationStep
from training.tests.upload_server import UPLOADS, FixtureServer

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, detail or ""))
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} — {type(exc).__name__}: {exc}")
        traceback.print_exc(limit=3)


def _seq(steps: list[OperationStep], seq_type: str = "upload") -> OperationSequence:
    seq = OperationSequence(site_url="x", domain="x", seq_type=seq_type, steps=steps)
    seq.variables = seq.declared_variables()
    return seq


def _upload_sequence(entry: str, *, selector: str = "#file", click: str = "",
                     link_selector: str = "") -> OperationSequence:
    steps = [
        OperationStep(1, "navigate", value="<ENTRY_URL>"),
        OperationStep(2, "upload_file", control_name="文件输入框", selector=selector,
                      value="<TEST_FILE>"),
    ]
    if click:
        steps.append(OperationStep(len(steps) + 1, "click", control_name="上传按钮",
                                   selector=click))
    steps.append(OperationStep(
        len(steps) + 1, "extract_link", control_name="分享链接",
        selector=link_selector, value="SHARE_URL",
        expected=Condition("link_found", target="SHARE_URL"),
    ))
    return _seq(steps)


# --------------------------------------------------------------------------- #
# 测试文件与链接解析
# --------------------------------------------------------------------------- #
def case_test_file(tmp: Path) -> str:
    tf = make_test_file(tmp / "test_files")
    assert tf.generated and Path(tf.path).is_file()
    assert tf.size_bytes == Path(tf.path).stat().st_size
    assert len(tf.sha256) == 64
    assert tf.token[:8] in tf.filename
    text = Path(tf.path).read_text(encoding="utf-8")
    assert tf.token in text and "TRAINING TEST FILE" in text
    assert "password" not in text.lower() and "secret" not in text.lower()

    back = load_test_file(tf.path)
    assert back.sha256 == tf.sha256 and back.size_bytes == tf.size_bytes
    assert back.token == tf.token and not back.generated

    try:
        load_test_file(tmp / "missing.txt")
    except ActionValidationError:
        pass
    else:
        raise AssertionError("不存在的测试文件应报错")
    return f"{tf.filename} {tf.size_bytes}B sha={tf.sha256[:12]}…"


def case_resolve() -> str:
    base = "https://example.com/dir/page.html"
    assert resolve_candidate("s/abc", base, source="anchor") == "https://example.com/dir/s/abc"
    assert resolve_candidate("/s/abc", base, source="anchor") == "https://example.com/s/abc"
    assert resolve_candidate("//cdn.example.com/x/1", base) == "https://cdn.example.com/x/1"
    assert resolve_candidate("other.example.org/s/9", "http://127.0.0.1:8080/p",
                            source="text") == "http://other.example.org/s/9"
    for bad in ("javascript:alert(1)", "blob:https://x/1", "data:text/html,1",
                "mailto:a@b.c", "#anchor"):
        assert resolve_candidate(bad, base) == "", bad
    return "相对/绝对/协议相对/无协议/非法协议 均已覆盖"


def case_extract_filters(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/")
    try:
        candidates, rejected = extract_share_links(
            session, entry_url=base + "/", token="", filename=""
        )
        assert not candidates, [c.url for c in candidates]
        reasons = {item["reason"] for item in rejected}
        assert any("广告" in r for r in reasons), reasons
        assert any("帮助" in r for r in reasons), reasons
    finally:
        session.close()

    # 分享页上应稳定选中该文件的链接，而不是广告或首页
    file_id = next(iter(UPLOADS))
    share_url = f"{base}/s/{file_id}"
    session = manager.open(share_url)
    try:
        candidates, rejected = extract_share_links(
            session, entry_url=base + "/", token="", filename=UPLOADS[file_id]["filename"]
        )
        assert candidates, "分享页上没找到候选"
        assert candidates[0].url.rstrip("/") == share_url, candidates[0].url
        assert all("doubleclick" not in c.url for c in candidates)
        assert any("广告" in item["reason"] for item in rejected)
    finally:
        session.close()
    return f"首页候选 0 条（排除 {len(rejected)}）；分享页选中 /s/{file_id[:6]}…"


def case_signals_and_policy(manager: SessionManager, base: str) -> str:
    expected = {
        "/login.html": "requires_auth",
        "/captcha.html": "captcha_required",
        "/paid.html": "payment_required",
        "/p2p.html": "p2p_sender_online",
    }
    seen = {}
    for path, policy in expected.items():
        session = manager.open(base + path)
        try:
            signals = page_signals(session, session.observe())
            got, code, evidence = classify_storage_policy(signals)
            assert got == policy, f"{path}: 期望 {policy} 实际 {got}（证据 {evidence}）"
            seen[path] = f"{got}/{code or '-'}"
        finally:
            session.close()
    return ", ".join(f"{k}={v}" for k, v in seen.items())


def case_resolve_readonly_text() -> str:
    """只读框/剪贴板里的普通文案不能拼成 URL（否则会编造分享链接）。"""
    base = "https://example.com/dir/page.html"
    for junk in ("Download", "复制链接", "Copy link", "上传完成"):
        assert resolve_candidate(junk, base, source="readonly_input") == "", junk
    assert resolve_candidate("s/abc", base, source="readonly_input") == "https://example.com/dir/s/abc"
    assert resolve_candidate("f/x.zip", base, source="clipboard") == "https://example.com/dir/f/x.zip"
    return "Download/复制链接 等文案不再被拼成 URL"


def case_share_auth_not_anonymous() -> str:
    """带 logo 的登录页不能被判成匿名托管，logo 也不能算下载入口。"""
    signals = {
        # page_signals() 会把 text 统一小写，测试按真实形态给小写文本
        "text": "sign in to continue. an account is required. home",
        "download_links": [{"href": "https://site.example/logo.png", "text": "Home"}],
        "password": False,
        "captcha": False,
    }
    assert _find_download_entry(signals, "https://site.example/s/abc") == ""
    policy, code, evidence = classify_storage_policy(signals, has_content_evidence=False)
    assert policy == "requires_auth" and code == "AUTH_REQUIRED", (policy, code, evidence)

    real = dict(
        signals,
        text="your file is ready",
        download_links=[{"href": "https://site.example/f/x.zip", "text": "Download"}],
    )
    assert _find_download_entry(real, "https://site.example/s/abc") == "https://site.example/f/x.zip"
    return "logo.png 不算入口；登录页判 requires_auth/AUTH_REQUIRED"


def case_hash_without_download(tmp: Path) -> str:
    """没有下载落盘文件时，hash_matches 不能拿原测试文件自比而通过。"""
    tf = make_test_file(tmp / "hash-probe")
    variables = {"TEST_FILE": tf.path, "ORIGINAL_SHA256": tf.sha256}
    try:
        _verify_expected(
            Condition("hash_matches", value="<ORIGINAL_SHA256>"), variables, None
        )
    except Exception as exc:  # noqa: BLE001 - 期望是 InvalidDownloadError
        assert "下载文件" in str(exc) or "DOWNLOADED_FILE" in str(exc), exc
        return f"无下载文件时拒绝: {type(exc).__name__}"
    raise AssertionError("没有下载文件时 hash_matches 竟然通过了（假成功）")


# --------------------------------------------------------------------------- #
# 执行器
# --------------------------------------------------------------------------- #
def case_execute_click(manager: SessionManager, base: str, tmp: Path) -> str:
    tf = make_test_file(tmp / "test_files")
    seq = _upload_sequence(base + "/click.html", click="#upload-btn")
    session = manager.open(base + "/click.html")
    try:
        variables = {"ENTRY_URL": base + "/click.html", "TEST_FILE": tf.path}
        result = execute_sequence(seq, variables, session, entry_url=base + "/click.html",
                                  test_file=tf, evidence_dir=tmp / "ev-click")
    finally:
        session.close()
    assert result.ok, result.error
    assert all(s.ok for s in result.steps), [(s.step, s.error) for s in result.steps]
    share = result.variables.get("SHARE_URL", "")
    assert share.startswith(base + "/s/"), share
    assert [s.action for s in result.steps] == ["navigate", "upload_file", "click", "extract_link"]
    assert (tmp / "ev-click" / "execution.json").is_file()
    return f"4 步全通过，分享链接 {share[len(base):]}"


def case_execute_auto(manager: SessionManager, base: str, tmp: Path) -> str:
    tf = make_test_file(tmp / "test_files")
    seq = _upload_sequence(base + "/auto.html")
    session = manager.open(base + "/auto.html")
    try:
        result = execute_sequence(
            seq, {"ENTRY_URL": base + "/auto.html", "TEST_FILE": tf.path}, session,
            entry_url=base + "/auto.html", test_file=tf, evidence_dir=tmp / "ev-auto",
        )
    finally:
        session.close()
    assert result.ok, result.error
    assert result.variables["SHARE_URL"].startswith(base + "/s/")
    return "自动上传（change 事件）也走通"


def case_execute_form(manager: SessionManager, base: str, tmp: Path) -> str:
    tf = make_test_file(tmp / "test_files")
    seq = _upload_sequence(base + "/form.html", click="#submit-btn")
    session = manager.open(base + "/form.html")
    try:
        result = execute_sequence(
            seq, {"ENTRY_URL": base + "/form.html", "TEST_FILE": tf.path}, session,
            entry_url=base + "/form.html", test_file=tf, evidence_dir=tmp / "ev-form",
        )
    finally:
        session.close()
    assert result.ok, result.error
    assert result.variables["SHARE_URL"].startswith(base + "/s/")
    return "表单 POST → 303 跳转后仍能提取链接"


def case_execute_no_link(manager: SessionManager, base: str, tmp: Path) -> str:
    tf = make_test_file(tmp / "test_files")
    seq = _upload_sequence(base + "/nolink.html", click="#upload-btn")
    session = manager.open(base + "/nolink.html")
    try:
        result = execute_sequence(
            seq, {"ENTRY_URL": base + "/nolink.html", "TEST_FILE": tf.path}, session,
            entry_url=base + "/nolink.html", test_file=tf,
            evidence_dir=tmp / "ev-nolink", link_timeout_ms=2000,
        )
    finally:
        session.close()
    assert not result.ok, "没有链接却判成功"
    assert result.error_code == "LINK_NOT_FOUND", result.error_code
    assert not result.variables.get("SHARE_URL")
    return "无链接时明确失败（LINK_NOT_FOUND），未编造 URL"


def case_execute_ambiguous(manager: SessionManager, base: str, tmp: Path) -> str:
    tf = make_test_file(tmp / "test_files")
    seq = _upload_sequence(base + "/ambiguous.html", selector="input[type=file]")
    session = manager.open(base + "/ambiguous.html")
    try:
        result = execute_sequence(
            seq, {"ENTRY_URL": base + "/ambiguous.html", "TEST_FILE": tf.path}, session,
            entry_url=base + "/ambiguous.html", test_file=tf, evidence_dir=tmp / "ev-amb",
        )
    finally:
        session.close()
    assert not result.ok
    assert result.error_code == "LOCATOR_AMBIGUOUS", result.error_code
    assert result.steps[1].action == "upload_file" and not result.steps[1].ok
    assert len(result.steps) == 2, "失败后不应继续执行剩余步骤"
    return "命中 2 个 file input → 拒绝执行，未误点第一个"


def case_execute_timeout(manager: SessionManager, base: str, tmp: Path) -> str:
    seq = _seq([
        OperationStep(1, "navigate", value="<ENTRY_URL>"),
        OperationStep(2, "wait", timeout_ms=1500,
                      expected=Condition("element_visible", target="#never-appears")),
    ])
    session = manager.open(base + "/auto.html")
    try:
        result = execute_sequence(
            seq, {"ENTRY_URL": base + "/auto.html"}, session,
            entry_url=base + "/auto.html", evidence_dir=tmp / "ev-timeout",
        )
    finally:
        session.close()
    assert not result.ok and result.error_code == "TIMEOUT", result.error_code
    return "预期条件超时 → TIMEOUT，不计成功"


def case_execute_navigate_invalid(manager: SessionManager, base: str, tmp: Path) -> str:
    seq = _seq([OperationStep(1, "navigate", value="javascript:alert(1)")])
    session = manager.open(base + "/auto.html")
    try:
        result = execute_sequence(seq, {}, session, entry_url=base, evidence_dir=tmp / "ev-nav")
    finally:
        session.close()
    assert not result.ok and result.error_code == "ACTION_INVALID", result.error_code
    return "javascript: 导航被拦在执行前"


def case_verify_share(manager: SessionManager, base: str, tmp: Path) -> str:
    tf = make_test_file(tmp / "test_files")
    file_id = "verifycase01"
    UPLOADS[file_id] = {
        "filename": tf.filename,
        "data": Path(tf.path).read_bytes(),
        "size": tf.size_bytes,
        "uploaded_at": "2026-11-30T00:00:00",
    }
    ok = verify_share_link(manager, f"{base}/s/{file_id}", test_file=tf,
                           entry_url=base + "/", evidence_dir=tmp / "ev-verify")
    assert ok["reachable"] and ok["anonymous"], ok
    assert ok["status"] == 200
    # 分享页上能看到测试文件名（文件名内含本次唯一标识），并有真实下载入口
    assert ok["filename_found"], ok
    assert ok["token_found"] is False  # 页面只展示文件名，不展示文件内容
    assert ok["download_entry"].endswith(f"/d/{file_id}")
    assert (tmp / "ev-verify" / "03-share-page.png").is_file()

    gone = verify_share_link(manager, f"{base}/s/deadbeef00", test_file=tf, entry_url=base)
    assert not gone["reachable"] and gone["status"] == 410, gone
    return f"可达/文件名/下载入口均确认；失效链接 status={gone['status']} 判不可用"


# --------------------------------------------------------------------------- #
# 上传训练
# --------------------------------------------------------------------------- #
def _new_store(tmp: Path) -> None:
    set_output_dir(tmp)
    store.init_db()


def case_train_upload_success(manager: SessionManager, base: str, tmp: Path) -> str:
    _new_store(tmp / "db_ok")
    result = train_upload(
        {"url": base + "/auto.html", "domain": "auto.test"},
        manager=manager,
        store=store,
        run_dir=tmp / "runs_ok",
        output_dir=tmp / "db_ok",
        link_timeout_ms=6000,
    )
    assert result["status"] == "succeeded", result
    assert result["share_link_found"] and result["share_verified"]
    assert result["storage_policy"] == "anonymous_hosted" and result["anonymous"]

    conn = store.connect()
    try:
        artifact = conn.execute("SELECT * FROM artifacts").fetchone()
        run = conn.execute("SELECT * FROM runs").fetchone()
        seq = conn.execute("SELECT * FROM sequences").fetchone()
        obs = conn.execute("SELECT COUNT(*) AS n FROM observations").fetchone()
    finally:
        conn.close()
    assert artifact and artifact["share_url"].startswith(base + "/s/")
    assert artifact["sha256_original"] == result["test_file"]["sha256"]
    assert artifact["uploaded_at"] and artifact["storage_policy"] == "anonymous_hosted"
    assert run["status"] == "succeeded" and run["phase"] == "verify"
    assert seq["status"] == "generated", "上传成功不等于 verified"
    assert obs["n"] >= 1

    ev = Path(result["evidence_dir"])
    for name in ("execution.json", "execution.md", "share-verification.json",
                 "link-candidates.json", "01-upload-page.png", "02-after-upload.png"):
        assert (ev / name).is_file(), name
    log = json.loads((ev / "execution.json").read_text(encoding="utf-8"))
    assert log["ok"] and all(s["elapsed_ms"] >= 0 for s in log["steps"])
    assert any(s["control_name"] for s in log["steps"]), "步骤日志缺少控件名"
    return f"run={result['run_id']} 证据 {len(list(ev.iterdir()))} 个文件"


def case_train_upload_blocked(manager: SessionManager, base: str, tmp: Path) -> str:
    expected = {
        "/login.html": ("AUTH_REQUIRED", "requires_auth"),
        "/captcha.html": ("CAPTCHA_REQUIRED", "captcha_required"),
        "/paid.html": ("PAYMENT_REQUIRED", "payment_required"),
    }
    seen = []
    for index, (path, (code, policy)) in enumerate(expected.items()):
        _new_store(tmp / f"db_blocked_{index}")
        result = train_upload(
            {"url": base + path, "domain": path.strip("/").replace(".html", "")},
            manager=manager, store=store, run_dir=tmp / f"runs_blocked_{index}",
            output_dir=tmp / f"db_blocked_{index}", link_timeout_ms=2000,
        )
        assert result["status"] == "blocked", (path, result)
        assert result["error_code"] == code, (path, result["error_code"])
        assert result["storage_policy"] == policy, (path, result["storage_policy"])
        assert not result["share_url"], "阻断流程不应编造分享链接"
        seen.append(f"{path}={code}")
    return "，".join(seen)


def case_train_upload_p2p(manager: SessionManager, base: str, tmp: Path) -> str:
    _new_store(tmp / "db_p2p")
    result = train_upload(
        {"url": base + "/p2p.html", "domain": "p2p.test"},
        manager=manager, store=store, run_dir=tmp / "runs_p2p",
        output_dir=tmp / "db_p2p", link_timeout_ms=6000,
    )
    assert result["status"] == "succeeded", result
    assert result["storage_policy"] == "p2p_sender_online", result["storage_policy"]
    assert result["share_verified"], result
    assert not result["anonymous"], "P2P 不应计入匿名托管"
    return "P2P 流程单独标记 p2p_sender_online，不计入 anonymous_hosted"


def case_train_upload_no_link(manager: SessionManager, base: str, tmp: Path) -> str:
    _new_store(tmp / "db_nolink")
    result = train_upload(
        {"url": base + "/nolink.html", "domain": "nolink.test"},
        manager=manager, store=store, run_dir=tmp / "runs_nolink",
        output_dir=tmp / "db_nolink", link_timeout_ms=2000,
    )
    assert result["status"] == "failed" and result["error_code"] == "LINK_NOT_FOUND", result
    assert not result["share_url"]
    conn = store.connect()
    try:
        artifact = conn.execute("SELECT * FROM artifacts").fetchone()
        run = conn.execute("SELECT * FROM runs").fetchone()
    finally:
        conn.close()
    assert run["status"] == "failed" and run["error_code"] == "LINK_NOT_FOUND"
    assert artifact and not artifact["share_url"], "失败也要留痕，但不能记链接"
    return "上传完成但无链接 → 失败留痕，不报成功"


def case_plan_rejected(tmp: Path) -> str:
    seq = _seq([OperationStep(1, "navigate", value="<ENTRY_URL>"),
                OperationStep(2, "run_js", value="alert(1)")])
    session = object()
    try:
        execute_sequence(seq, {"ENTRY_URL": "https://x.test"}, session)
    except PlanValidationError as exc:
        return f"非法动作被拒: {exc.message[:40]}…"
    raise AssertionError("非法次序表应被拒绝")


def case_cli_plan(manager: SessionManager, base: str, tmp: Path) -> str:
    import subprocess

    project_root = Path(__file__).resolve().parents[2]
    plan_dir = tmp / "plan_in"
    plan_dir.mkdir(parents=True, exist_ok=True)
    seq = _upload_sequence(base + "/click.html", click="#upload-btn")
    seq.site_url = base + "/click.html"
    seq.domain = "click.test"
    plan_path = plan_dir / "click_upload_v1.json"
    plan_path.write_text(seq.to_json(), encoding="utf-8")

    out = tmp / "cli_out"
    # 用子进程跑，避免与当前进程里已启动的 Playwright 会话冲突
    proc = subprocess.run(
        [sys.executable, "-m", "training.train",
         "--mode", "execute", "--plan", str(plan_path),
         "--output-dir", str(out), "--link-timeout", "6", "--delay", "0", "--show", "0"],
        cwd=str(project_root), capture_output=True, text=True, timeout=180,
        encoding="utf-8", errors="replace",
    )
    assert proc.returncode == 0, f"退出码 {proc.returncode}\n{proc.stdout[-800:]}\n{proc.stderr[-800:]}"
    summary_file = next((out / "runs").glob("*/run_summary.json"))
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["schema"] == "training_run_summary/step5"
    assert summary["counts"]["upload_succeeded"] == 1, summary["counts"]
    assert summary["results"][0]["share_url"].startswith(base + "/s/")
    assert (out / "training.db").is_file()
    return "导出的 JSON 次序表可直接执行（CLI --plan）"


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main() -> int:
    UPLOADS.clear()
    original_output = CONFIG["output_dir"]
    tmp_root = Path(tempfile.mkdtemp(prefix="step5-exec-"))
    manager = SessionManager()
    with FixtureServer() as server:
        base = server.base_url
        # 先造一个分享页，供提取/复核用例使用
        UPLOADS["seed000001"] = {
            "filename": "seed-file.txt", "data": b"hello", "size": 5,
            "uploaded_at": "2026-11-30T00:00:00",
        }

        check("测试文件生成与记录", lambda: case_test_file(tmp_root))
        check("链接解析（相对/无协议/非法协议）", case_resolve)
        check("只读框文案不拼成 URL", case_resolve_readonly_text)
        check("分享页鉴权不被 logo 绕过", case_share_auth_not_anonymous)
        check("无下载文件不通过哈希校验", lambda: case_hash_without_download(tmp_root))
        check("链接提取的排除规则", lambda: case_extract_filters(manager, base))
        check("阻断与存储形态分类", lambda: case_signals_and_policy(manager, base))
        check("执行器：点击提交上传", lambda: case_execute_click(manager, base, tmp_root))
        check("执行器：自动上传", lambda: case_execute_auto(manager, base, tmp_root))
        check("执行器：表单提交后跳转", lambda: case_execute_form(manager, base, tmp_root))
        check("执行器：无链接不误报", lambda: case_execute_no_link(manager, base, tmp_root))
        check("执行器：定位不唯一即失败", lambda: case_execute_ambiguous(manager, base, tmp_root))
        check("执行器：条件超时即失败", lambda: case_execute_timeout(manager, base, tmp_root))
        check("执行器：非法导航被拦", lambda: case_execute_navigate_invalid(manager, base, tmp_root))
        check("分享链接新上下文复核", lambda: case_verify_share(manager, base, tmp_root))
        check("上传训练：全链路成功", lambda: case_train_upload_success(manager, base, tmp_root))
        check("上传训练：账号/验证码/付费阻断", lambda: case_train_upload_blocked(manager, base, tmp_root))
        check("上传训练：P2P 单独分类", lambda: case_train_upload_p2p(manager, base, tmp_root))
        check("上传训练：无链接失败留痕", lambda: case_train_upload_no_link(manager, base, tmp_root))
        check("执行器：脏计划被拒", lambda: case_plan_rejected(tmp_root))
        check("CLI：执行导出的上传次序表", lambda: case_cli_plan(manager, base, tmp_root))

    manager.close()
    set_output_dir(original_output)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n结果: {passed}/{len(RESULTS)} 通过")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())

"""Step6 验收自测：真实下载、文件校验、一次性链接与失败场景。

覆盖 todo_training.md Step6 的验收点：

1. 从 Step5 分享链接进入，新上下文观察并重新规划下载（不用上传首页快照）；
2. 点击下载按钮触发浏览器下载事件；文件落到本次 run 的独立目录；
3. 只有字节数与 SHA-256 一致才算成功；HTML 页面、篡改文件、超时都判失败；
4. 记录下载次序表，保留 `file_exists` / `hash_matches` 机器可执行条件；
5. 一次性链接下载后失效、链接有效期/需原会话的识别；
6. 完整流程（上传+下载）后上传与下载次序表都为 `verified`。

运行（项目根目录）：

    python -m training.tests.check_downloader

不联网：样例站点由本地 HTTP 服务提供，真实接收上传并返回可下载的字节。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training import store
from training.browser import SessionManager
from training.config import CONFIG, set_output_dir
from training.errors import InvalidDownloadError
from training.executor import (
    FileExpectation,
    download_direct,
    execute_sequence,
    make_test_file,
    page_signals,
    probe_link_policy,
    train_download,
    train_upload,
    verify_file,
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


def _seq(steps: list[OperationStep]) -> OperationSequence:
    seq = OperationSequence(site_url="x", domain="x", seq_type="download", steps=steps)
    seq.variables = seq.declared_variables()
    return seq


def _seed(tf, **flags) -> str:
    fid = f"dl{int(time.time() * 1000) % 10_000_000:07d}"
    record = {
        "filename": tf.filename,
        "data": Path(tf.path).read_bytes(),
        "size": tf.size_bytes,
        "uploaded_at": "2026-12-02T00:00:00",
    }
    record.update(flags)
    UPLOADS[fid] = record
    return fid


def _artifact(store, base: str, file_id: str, tf, *, suffix: str = "", service_id: str = "srv_dl_test"):
    run_id = store.create_run(service_id, mode="upload", seq_type="upload")
    artifact_id = store.save_artifact(
        run_id, service_id, filename=tf.filename, size_bytes=tf.size_bytes,
        sha256_original=tf.sha256, share_url=f"{base}/s/{file_id}{suffix}",
        storage_policy="anonymous_hosted",
    )
    store.finish_run(run_id, "succeeded")
    return store.get_artifact(artifact_id)


def _new_store(tmp: Path) -> None:
    set_output_dir(tmp)
    store.init_db()


def _sha(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# 文件校验
# --------------------------------------------------------------------------- #
def case_verify_file(tmp: Path) -> str:
    tf = make_test_file(tmp / "files")
    path = Path(tf.path)

    ok = verify_file(FileExpectation(sha256=tf.sha256, size_bytes=tf.size_bytes), path)
    assert ok["ok"] and ok["sha256"] == tf.sha256 and ok["size_bytes"] == tf.size_bytes

    wrong_hash = verify_file(FileExpectation(sha256="0" * 64), path)
    assert not wrong_hash["ok"] and any("SHA-256" in r for r in wrong_hash["reasons"])

    wrong_size = verify_file(FileExpectation(sha256=tf.sha256, size_bytes=tf.size_bytes + 1), path)
    assert not wrong_size["ok"] and any("字节数" in r for r in wrong_size["reasons"])

    html = tmp / "error.html"
    html.write_text("<!DOCTYPE html><html><body>error</body></html>", encoding="utf-8")
    as_html = verify_file(FileExpectation(sha256=tf.sha256), html)
    assert not as_html["ok"] and as_html["is_html"], as_html

    missing = verify_file(FileExpectation(sha256=tf.sha256), tmp / "nope.bin")
    assert not missing["ok"] and "文件不存在" in missing["reasons"]

    no_expect = verify_file(FileExpectation(), path)
    assert not no_expect["ok"], "没有期望值时不能判成功"

    # 只给字节数不给哈希：同尺寸的错文件会蒙混过关，契约要求必须拒绝
    size_only = verify_file(FileExpectation(size_bytes=tf.size_bytes), path)
    assert not size_only["ok"], "只有字节数时不能判成功"
    assert any("SHA-256" in r for r in size_only["reasons"]), size_only
    return "字节/哈希/HTML/缺失/仅字节数 均判定正确"


# --------------------------------------------------------------------------- #
# 完整流程：上传 → 关闭上传页 → 新上下文下载 → 哈希校验
# --------------------------------------------------------------------------- #
def case_full_flow(manager: SessionManager, base: str, tmp: Path) -> str:
    _new_store(tmp / "db_flow")
    service = {"url": base + "/auto.html", "domain": "auto.test"}
    up = train_upload(service, manager=manager, store=store,
                      run_dir=tmp / "run_flow", output_dir=tmp / "db_flow",
                      link_timeout_ms=6000)
    assert up["status"] == "succeeded", up
    artifact = store.get_artifact(up["artifact_id"])
    assert artifact and artifact["share_url"], artifact

    down = train_download(service, artifact, manager=manager, store=store,
                          run_dir=tmp / "run_flow", output_dir=tmp / "db_flow",
                          timeout_ms=20000)
    assert down["status"] == "succeeded", down
    assert down["download_sha256"] == artifact["sha256_original"], down["verification"]
    assert down["download_size"] == artifact["size_bytes"]
    downloaded = Path(down["downloaded_path"])
    assert downloaded.is_file() and _sha(downloaded) == artifact["sha256_original"]

    art = store.get_artifact(up["artifact_id"])
    assert art["download_path"] == str(downloaded)
    assert art["download_sha256"] == art["sha256_original"] and art["downloaded_at"]

    conn = store.connect()
    try:
        seqs = {r["seq_type"]: dict(r) for r in conn.execute("SELECT * FROM sequences")}
        runs = [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY started_at")]
    finally:
        conn.close()
    assert seqs["upload"]["status"] == "verified", seqs["upload"]
    assert seqs["download"]["status"] == "verified", seqs["download"]
    assert seqs["download"]["is_current"] == 1
    assert [r["mode"] for r in runs][-2:] == ["upload", "download"], runs
    assert runs[-1]["status"] == "succeeded" and runs[-1]["phase"] == "verify"

    plan = json.loads((tmp / "run_flow" / "plans" /
                       f"auto.test_download_v{seqs['download']['version']}.json").read_text(encoding="utf-8"))
    actions = [s["action"] for s in plan["steps"]]
    assert actions[0] == "navigate" and "download" in actions, actions
    assert any((s["expected"] or {}).get("type") == "hash_matches" for s in plan["steps"])
    assert any((s["expected"] or {}).get("type") == "file_exists" for s in plan["steps"])

    ev = Path(down["evidence_dir"])
    for name in ("execution.json", "execution.md", "file-verification.json",
                 "download-policy.json", "01-share-page.png", "02-after-download.png"):
        assert (ev / name).is_file(), name
    return f"上传+下载均 verified；{down['download_size']}B sha={down['download_sha256'][:12]}…"


def case_tampered(manager: SessionManager, base: str, tmp: Path) -> str:
    _new_store(tmp / "db_tamper")
    tf = make_test_file(tmp / "files")
    fid = _seed(tf)
    artifact = _artifact(store, base, fid, tf, suffix="?tamper=1")
    down = train_download({"url": base + "/auto.html", "domain": "tamper.test"}, artifact,
                          manager=manager, store=store, run_dir=tmp / "run_tamper",
                          output_dir=tmp / "db_tamper", timeout_ms=20000)
    assert down["status"] == "failed", down
    assert down["error_code"] == "HASH_MISMATCH", down["error_code"]
    assert not down["verification"]["ok"]
    conn = store.connect()
    try:
        seq = dict(conn.execute("SELECT * FROM sequences WHERE seq_type='download'").fetchone())
    finally:
        conn.close()
    assert seq["status"] == "generated", "哈希不符不能标 verified"
    return "篡改字节 → HASH_MISMATCH，下载次序表保持 generated"


def case_html_response(manager: SessionManager, base: str, tmp: Path) -> str:
    _new_store(tmp / "db_html")
    tf = make_test_file(tmp / "files")
    fid = _seed(tf)
    session = manager.open(base + "/auto.html")
    try:
        try:
            download_direct(session, f"{base}/dl/{fid}?html=1", tmp / "dl_html")
        except InvalidDownloadError as exc:
            message = exc.message
        else:
            raise AssertionError("HTML 响应应被拒绝")
    finally:
        session.close()
    return f"直接请求 HTML → INVALID_FILE（{message[:24]}…）"


def case_direct_response(manager: SessionManager, base: str, tmp: Path) -> str:
    _new_store(tmp / "db_direct")
    tf = make_test_file(tmp / "files")
    fid = _seed(tf)
    seq = _seq([
        OperationStep(1, "download", control_name="直接文件", value="<SHARE_URL>",
                      params={"save_to": "DOWNLOAD_DIR"}, timeout_ms=20000),
        OperationStep(2, "verify", expected=Condition("file_exists", value="<DOWNLOADED_FILE>")),
        OperationStep(3, "verify", expected=Condition("hash_matches", value="<ORIGINAL_SHA256>")),
    ])
    download_dir = tmp / "dl_direct"
    download_dir.mkdir(parents=True, exist_ok=True)
    session = manager.open(base + "/auto.html")
    try:
        result = execute_sequence(
            seq, {"SHARE_URL": f"{base}/dl/{fid}", "DOWNLOAD_DIR": str(download_dir),
                  "ORIGINAL_SHA256": tf.sha256},
            session, entry_url=base + "/auto.html", evidence_dir=tmp / "ev_direct",
        )
    finally:
        session.close()
    assert result.ok, result.error
    path = Path(result.variables["DOWNLOADED_FILE"])
    assert path.is_file() and _sha(path) == tf.sha256
    return f"直接文件响应落盘并哈希一致（{path.name}）"


def case_download_timeout(manager: SessionManager, base: str, tmp: Path) -> str:
    tf = make_test_file(tmp / "files")
    fid = _seed(tf)
    seq = _seq([
        OperationStep(1, "download", control_name="下载", selector="#download",
                      params={"save_to": "DOWNLOAD_DIR"}, timeout_ms=1500,
                      expected=Condition("download_started", timeout_ms=1500)),
    ])
    session = manager.open(f"{base}/s/{fid}?nodead=1")
    try:
        result = execute_sequence(
            seq, {"SHARE_URL": f"{base}/s/{fid}?nodead=1", "DOWNLOAD_DIR": str(tmp / "dl_to")},
            session, entry_url=base, evidence_dir=tmp / "ev_to",
        )
    finally:
        session.close()
    assert not result.ok and result.error_code == "TIMEOUT", (result.ok, result.error_code)
    assert not result.variables.get("DOWNLOADED_FILE")
    return "点击无下载事件 → TIMEOUT，未产生假文件"


def case_one_time_consumed(manager: SessionManager, base: str, tmp: Path) -> str:
    _new_store(tmp / "db_one")
    tf = make_test_file(tmp / "files")
    fid = _seed(tf)
    artifact = _artifact(store, base, fid, tf, suffix="?one=1")
    service = {"url": base + "/auto.html", "domain": "one.test"}

    first = train_download(service, artifact, manager=manager, store=store,
                           run_dir=tmp / "run_one", output_dir=tmp / "db_one", timeout_ms=20000)
    assert first["status"] == "succeeded", first
    assert first["link_policy"]["one_time"], first["link_policy"]

    second = train_download(service, store.get_artifact(artifact["artifact_id"]),
                            manager=manager, store=store,
                            run_dir=tmp / "run_one", output_dir=tmp / "db_one", timeout_ms=20000)
    assert second["status"] == "link_consumed", second
    assert second["error_code"] == "LINK_CONSUMED"
    return "首次成功且标记 one_time；再次打开 HTTP 410 → LINK_CONSUMED"


def case_password(manager: SessionManager, base: str, tmp: Path) -> str:
    _new_store(tmp / "db_pwd")
    tf = make_test_file(tmp / "files")
    fid = _seed(tf)
    artifact = _artifact(store, base, fid, tf, suffix="?password=1")
    down = train_download({"url": base + "/auto.html", "domain": "pwd.test"}, artifact,
                          manager=manager, store=store, run_dir=tmp / "run_pwd",
                          output_dir=tmp / "db_pwd", timeout_ms=15000)
    assert down["status"] == "blocked", down
    assert down["error_code"] == "AUTH_REQUIRED", down["error_code"]
    assert not down["downloaded_path"]
    return "密码分享页 → blocked / AUTH_REQUIRED，未下载"


def case_link_policy_signals(manager: SessionManager, base: str) -> str:
    tf = make_test_file(Path(tempfile.gettempdir()) / "step6-files")
    fid = _seed(tf)
    session = manager.open(f"{base}/s/{fid}?expires=1&session=1")
    try:
        signals = page_signals(session, session.observe())
        policy = probe_link_policy(signals)
    finally:
        session.close()
    assert policy["expiring"] and policy["session_bound"], policy
    assert not policy["one_time"]
    assert "expires in" in " ".join(policy["evidence"])
    return f"识别 expiring/session_bound：{policy['evidence'][:3]}"


def case_cli_download(base: str, tmp: Path) -> str:
    tf = make_test_file(tmp / "files")
    fid = _seed(tf)
    out = tmp / "cli_dl"
    project_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "-m", "training.train", "--mode", "download",
         "--share-url", f"{base}/s/{fid}", "--sha256", tf.sha256, "--size", str(tf.size_bytes),
         "--output-dir", str(out), "--download-timeout", "20"],
        cwd=str(project_root), capture_output=True, text=True, timeout=180,
        encoding="utf-8", errors="replace",
    )
    assert proc.returncode == 0, f"{proc.returncode}\n{proc.stdout[-600:]}\n{proc.stderr[-600:]}"
    summary_file = next((out / "runs").glob("*/run_summary.json"))
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["schema"] == "training_run_summary/step6-download"
    assert summary["counts"]["download_succeeded"] == 1, summary["counts"]
    assert summary["results"][0]["download_sha256"] == tf.sha256
    return "CLI --mode download 校验通过（share-url + sha256）"


def case_missing_artifact(manager: SessionManager, tmp: Path) -> str:
    _new_store(tmp / "db_missing")
    down = train_download({"url": "https://example.invalid", "domain": "x"},
                          {"share_url": "", "sha256_original": ""},
                          manager=manager, store=store, run_dir=tmp / "run_missing",
                          output_dir=tmp / "db_missing")
    assert down["status"] == "failed" and down["error_code"] == "MISSING_ARTIFACT", down
    return "没有分享链接/哈希 → MISSING_ARTIFACT，不发起下载"


def main() -> int:
    UPLOADS.clear()
    original_output = CONFIG["output_dir"]
    tmp_root = Path(tempfile.mkdtemp(prefix="step6-dl-"))
    manager = SessionManager()
    with FixtureServer() as server:
        base = server.base_url
        check("文件校验：字节/哈希/HTML/缺失", lambda: case_verify_file(tmp_root))
        check("完整流程：上传→下载→哈希一致", lambda: case_full_flow(manager, base, tmp_root))
        check("失败：篡改文件", lambda: case_tampered(manager, base, tmp_root))
        check("失败：HTML 错误页", lambda: case_html_response(manager, base, tmp_root))
        check("直接文件响应下载", lambda: case_direct_response(manager, base, tmp_root))
        check("失败：下载超时", lambda: case_download_timeout(manager, base, tmp_root))
        check("一次性链接消耗", lambda: case_one_time_consumed(manager, base, tmp_root))
        check("密码分享页阻断", lambda: case_password(manager, base, tmp_root))
        check("链接条件识别（有效期/原会话）", lambda: case_link_policy_signals(manager, base))
        check("CLI：download 模式", lambda: case_cli_download(base, tmp_root))
        check("缺少 artifact 元数据", lambda: case_missing_artifact(manager, tmp_root))

    manager.close()
    set_output_dir(original_output)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n结果: {passed}/{len(RESULTS)} 通过")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())

"""T21 回归（R7 重测前）：入口条件、SPA 提交重观察、链接校验、导出与覆盖。

R7-A（14 站实跑）暴露的四类工具问题：

1. **F-R7-01 入口条件与真实页不符**：`securetransfer.fr` / `fstmp.com` 计划等
   `element_hidden`，执行期输入框却是可见拖拽区 → 100% 超时；`wdfiles.ru` 是
   条件超时写死 15s，慢站必挂。
2. **F-R7-02 SPA 提交选错**：snapshare 的「Send / Create code and share files」是模式卡，
   share2file 的 `#send` 是导航语；计划选错，T17 护栏只能拒点。
3. **F-R7-05 链接校验**：filexl 抓到 `t.me/share/url?...`、kipmi 把 `/dashboard`
   记成分享链接还判“成功”。
4. **F-R7-03/04 导出与覆盖**：`detail.direct_fetch` 没进 eval.json；未执行的 target
   在 coverage 里继续沿用上一批的 L1。

覆盖（全部本地 fixture，不联网）：

1. 隐藏文件框 → `element_present`，超时 = max(nav_timeout, 30s)；
2. 同一条件在“输入框可见”的页面上能通过（旧的 `element_hidden` 会超时）；
3. full 模式选完文件后重观察一次换提交控件，且**不会二次选文件**（change 事件只 1 次）；
4. 关闭重观察时维持旧行为（定位不到就失败）；
5. 模式卡 / 分段卡不进提交候选；
6. 社交分享域名与 `/dashboard` 一律不算分享链接，`/s/<token>` 仍可用；
7. 导出：`direct_fetch` 原样进 eval.json，L3-F 缺它直接失败；
8. 导出：未执行 target = `NOT_EXECUTED`（不再静默 L1）；
9. 覆盖：同一 seq 由后一批覆盖前一批（R7 覆盖 R6），unique_seq 只算一行。

运行：python -m training.tests.check_t21
"""

from __future__ import annotations

import csv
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

from training.analyzer import _entry_timeout_ms, _pick_submit, plan_upload
from training.browser import SessionManager
from training.config import CONFIG
from training.executor import (
    TestFile,
    _exclusion_reason,
    _strong_signal,
    execute_sequence,
    extract_share_links,
)
from training.models import Condition, OperationSequence, OperationStep
from training.plan_validator import CandidateSet
from training.tests.check_t11 import check, RESULTS  # noqa: E402

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
EXPORT = SCRIPTS / "export_eval.py"
COVERAGE = SCRIPTS / "check_coverage.py"

FIXTURES = {
    # 隐藏文件框（计划期）
    "/hp-hidden.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Hidden input</title></head><body>
<h1>Send a file</h1>
<input id="file" type="file" hidden>
</body></html>""",
    # 同一结构，但输入框是可见的拖拽区（执行期）
    "/hp-visible.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Visible input</title></head><body>
<h1>Send a file</h1>
<input id="file" type="file" style="width:320px;height:40px">
</body></html>""",
    # 选完文件才出现提交按钮；用计数器证明只选了一次文件
    "/reobserve.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Reobserve</title></head><body>
<div id="zone">
  <input id="f" type="file">
  <button id="go" style="display:none">Upload file</button>
</div>
<script>
window.__changes = 0;
document.getElementById('f').addEventListener('change', function () {
  window.__changes += 1;
  document.getElementById('go').style.display = 'inline-block';
});
</script>
</body></html>""",
    # 模式卡 + 真提交：模式卡在 DOM 前面，且同样邻近文件框
    "/mode-card.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Mode card</title></head><body>
<div id="zone">
  <input id="f" type="file">
  <button id="mode" type="button">Send / Create code and share files</button>
  <button id="real" type="submit">Upload file</button>
</div>
</body></html>""",
    # 分享页伪装：页面自己就是 /dashboard，链接里还有社交分享按钮
    "/dashboard": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Dashboard</title></head><body>
<a href="https://t.me/share/url?url=https%3A%2F%2Fexample.test%2Fs%2FAbC123&amp;text=probe.txt">Telegram</a>
<a href="/dashboard">Dashboard</a>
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

    def log_message(self, *args):  # noqa: D401 - 静音
        return


class _Server:
    def __enter__(self):
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        return False


# --------------------------------------------------------------------------- #
# 1-2 入口条件
# --------------------------------------------------------------------------- #
def case_entry_present_condition(manager, base) -> str:
    """隐藏文件框 → element_present；超时跟 nav_timeout（≥30s），导航步一致。"""
    old = CONFIG.get("nav_timeout_ms")
    try:
        CONFIG["nav_timeout_ms"] = 45_000
        session = manager.open(base + "/hp-hidden.html")
        snapshot = session.observe(settle=True)
        assert snapshot.file_inputs_total == 1, snapshot.file_inputs_total
        outcome = plan_upload(site_url=base + "/hp-hidden.html", domain="hp.test", snapshot=snapshot)
        assert outcome.seq is not None, outcome.rule_error
        nav = outcome.seq.steps[0]
        assert nav.action == "navigate", nav.action
        assert nav.expected.type == "element_present", nav.expected.type
        assert nav.expected.timeout_ms == 45_000, nav.expected.timeout_ms
        assert nav.timeout_ms == 45_000, nav.timeout_ms

        CONFIG["nav_timeout_ms"] = 8_000
        assert _entry_timeout_ms() == 30_000, _entry_timeout_ms()
    finally:
        CONFIG["nav_timeout_ms"] = old
    return "隐藏文件框 → element_present；条件/导航超时 = max(nav,30s)（45s→45s，8s→30s）"


def _exec_nav(base_url: str, condition: Condition, session, tmp: Path) -> bool:
    seq = OperationSequence(
        site_url=base_url, domain="hp.test", seq_type="upload",
        variables=["ENTRY_URL"],
        steps=[OperationStep(step=1, action="navigate", value=base_url,
                             timeout_ms=5_000, expected=condition)],
    )
    vars_ = {"ENTRY_URL": base_url, "DOWNLOAD_DIR": str(tmp), "TEST_FILE": str(tmp / "f.bin")}
    result = execute_sequence(seq, vars_, session, entry_url=base_url)
    return result.ok


def case_entry_present_passes_when_visible(manager, base) -> str:
    """输入框可见时：element_present 通过；element_hidden 超时（旧行为的反例）。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        (tmp / "f.bin").write_bytes(b"x")
        session = manager.open(base + "/hp-visible.html")
        ok_new = _exec_nav(base + "/hp-visible.html", Condition("element_present", target="#file", timeout_ms=1500), session, tmp)
        ok_old = _exec_nav(base + "/hp-visible.html", Condition("element_hidden", target="#file", timeout_ms=1500), session, tmp)
    assert ok_new is True, "element_present 在可见输入框上应通过"
    assert ok_old is False, "element_hidden 在可见输入框上应超时（这正是 R7 的坑）"
    return "可见输入框：element_present 通过，element_hidden 超时（旧行为反例成立）"


# --------------------------------------------------------------------------- #
# 3-4 full 重观察
# --------------------------------------------------------------------------- #
def _upload_seq(base_url: str, click_selector: str) -> OperationSequence:
    return OperationSequence(
        site_url=base_url, domain="reobserve.test", seq_type="upload",
        variables=["ENTRY_URL", "TEST_FILE"],
        steps=[
            OperationStep(step=1, action="navigate", value=base_url, timeout_ms=5_000,
                          expected=Condition("element_present", target="#f", timeout_ms=5_000)),
            OperationStep(step=2, action="upload_file", selector="#f", value="<TEST_FILE>",
                          timeout_ms=5_000),
            OperationStep(step=3, action="click", selector=click_selector,
                          params={"submit_guard": True}, timeout_ms=3_000),
        ],
    )


def case_reobserve_finds_submit(manager, base) -> str:
    """计划里的提交控件不存在 → 选完文件后重观察，换到真实按钮，且只选了一次文件。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        test_file = tmp / "probe.txt"
        test_file.write_bytes(b"probe")
        tf = TestFile(path=str(test_file), filename="probe.txt", size_bytes=5,
                      sha256="0" * 64, token="")
        session = manager.open(base + "/reobserve.html")
        result = execute_sequence(
            _upload_seq(base + "/reobserve.html", "#old-submit"),
            {"TEST_FILE": str(test_file), "ENTRY_URL": base + "/reobserve.html",
             "DOWNLOAD_DIR": str(tmp / "dl")},
            session,
            entry_url=base + "/reobserve.html", test_file=tf,
            evidence_dir=tmp / "ev", allow_reobserve=True,
        )
        changes = session.page.evaluate("() => window.__changes")
    assert result.ok, result.error
    assert result.reobserve.get("to") == "#go", result.reobserve
    assert result.reobserve.get("reason") == "missing", result.reobserve
    assert changes == 1, f"重观察不得二次选文件，change 事件应=1，实际={changes}"
    return "full 重观察换控件 #old-submit → #go；change 事件=1（没有二次选文件）"


def case_reobserve_disabled(manager, base) -> str:
    """不开重观察时保持旧行为：定位不到就失败，不偷偷换控件。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        test_file = tmp / "probe.txt"
        test_file.write_bytes(b"probe")
        tf = TestFile(path=str(test_file), filename="probe.txt", size_bytes=5,
                      sha256="0" * 64, token="")
        session = manager.open(base + "/reobserve.html")
        result = execute_sequence(
            _upload_seq(base + "/reobserve.html", "#old-submit"),
            {"TEST_FILE": str(test_file), "ENTRY_URL": base + "/reobserve.html",
             "DOWNLOAD_DIR": str(tmp / "dl")},
            session,
            entry_url=base + "/reobserve.html", test_file=tf,
            evidence_dir=tmp / "ev", allow_reobserve=False,
        )
    assert not result.ok, "关闭重观察时应按原计划失败"
    assert result.error_code == "LOCATOR_NOT_FOUND", result.error_code
    assert not result.reobserve, result.reobserve
    return "allow_reobserve=False：原计划 #old-submit 定位失败（LOCATOR_NOT_FOUND），不换控件"


# --------------------------------------------------------------------------- #
# 5 模式卡
# --------------------------------------------------------------------------- #
def case_mode_card_not_submit(manager, base) -> str:
    session = manager.open(base + "/mode-card.html")
    snapshot = session.observe(settle=True)
    candidates = CandidateSet.from_snapshot(snapshot, "upload")
    picked = _pick_submit(candidates)
    assert picked is not None, "真实提交按钮应该被选中"
    assert picked.selector == "#real", (picked.selector, picked.label)
    assert "create code" not in (picked.label or "").lower(), picked.label
    return "模式卡「Send / Create code and share files」被排除，选中 #real「Upload file」"


# --------------------------------------------------------------------------- #
# 6 链接校验
# --------------------------------------------------------------------------- #
def case_link_exclusion_rules(manager, base) -> str:
    for bad in ("https://t.me/share/url?url=https%3A%2F%2Fx.test%2Fs%2FAbC123&text=probe.txt",
                "https://twitter.com/intent/tweet?url=https%3A%2F%2Fx.test%2Fs%2FAbC123"):
        reason = _exclusion_reason(bad, base + "/")
        assert "社交" in reason, (bad, reason)
    for generic in ("https://x.test/dashboard", "https://x.test/home", "https://x.test/account",
                    "https://x.test/login"):
        reason = _exclusion_reason(generic, base + "/")
        # /login 既命中账号类词表也命中通用页，两种归因都算排除
        assert "通用页面" in reason or "账号" in reason, (generic, reason)
        assert _strong_signal(generic, token="", filename="probe.txt", source="page_url") is False, generic
    good = "https://x.test/s/AbC123xY"
    assert _strong_signal(good, token="", filename="probe.txt", source="page_url") is True, good
    return ("t.me/twitter 判社交；/dashboard /home /account /login 判通用页；"
            "/s/AbC123xY（8 位含数字）仍算强证据——T23 起 6 位短码不再算高熵")


def case_link_extract_rejects_dashboard(manager, base) -> str:
    session = manager.open(base + "/dashboard")
    candidates, rejected = extract_share_links(session, entry_url=base + "/", filename="probe.txt")
    reasons = " ".join(item.get("reason", "") for item in rejected)
    urls = [c.url for c in candidates]
    assert not any("t.me" in u or u.rstrip("/").endswith("/dashboard") for u in urls), urls
    assert any(u.rstrip("/").endswith("/s/AbC123xY") for u in urls), urls
    assert "社交" in reasons, reasons
    assert "通用页面" in reasons, reasons
    return "整页采集：t.me 与 /dashboard 被排除，/s/AbC123xY 保留（不会把 /dashboard 记成功）"


# --------------------------------------------------------------------------- #
# 7-9 导出与覆盖
# --------------------------------------------------------------------------- #
def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=180)


def case_export_direct_fetch() -> str:
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        payload = {
            "batch_id": "batch_t21_a", "head": "7caf1e6", "mode": "full",
            "updated_at": "2026-12-10T10:00:00", "items": [
                {"source_row": 6, "entry_url": "https://l3f.test", "domain": "l3f.test",
                 "status": "succeeded", "error_code": "OK",
                 "detail": {"level": "L3-F", "reason": "OK", "direct_fetch": {
                     "url": "https://l3f.test/dl/AbC123", "bytes": 2048,
                     "sha256": "a" * 64, "date": "2026-12-10", "no_cookie": True}},
                 "updated_at": "2026-12-10T10:00:00"},
                {"source_row": 7, "entry_url": "https://skip.test", "domain": "skip.test",
                 "status": "pending", "error_code": None, "detail": {},
                 "updated_at": "2026-12-10T10:00:00"},
            ],
        }
        cp = root / "batch_checkpoint.json"
        cp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        proc = _run([sys.executable, str(EXPORT), "--checkpoint", str(cp),
                     "--out-dir", str(out), "--expect-rows", "2", "--head", "7caf1e6"])
        assert proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")
        data = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        sites = {s["url"]: s for s in data["sites"]}
        fetch = sites["https://l3f.test"].get("direct_fetch") or {}
        assert fetch.get("url") == "https://l3f.test/dl/AbC123", fetch
        assert fetch.get("sha256") == "a" * 64, fetch

        # L3-F 缺 direct_fetch → 必须失败，不落盘
        payload["items"][0]["detail"].pop("direct_fetch")
        cp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        out2 = root / "out2"
        proc2 = _run([sys.executable, str(EXPORT), "--checkpoint", str(cp),
                      "--out-dir", str(out2), "--expect-rows", "2", "--head", "7caf1e6"])
        assert proc2.returncode == 2, (proc2.returncode, proc2.stdout, proc2.stderr)
        assert "direct_fetch" in ((proc2.stdout or "") + (proc2.stderr or "")), proc2.stdout
        assert not (out2 / "eval.csv").exists(), "校验失败不得落盘"
    return "eval.json 带 direct_fetch；L3-F 缺它 → exit 2 且不落盘"


def case_export_not_executed() -> str:
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        payload = {
            "batch_id": "batch_t21_b", "head": "7caf1e6", "mode": "full",
            "updated_at": "2026-12-10T10:00:00", "items": [
                {"source_row": 8, "entry_url": "https://skip.test", "domain": "skip.test",
                 "status": "pending", "error_code": None, "detail": {},
                 "updated_at": "2026-12-10T10:00:00"},
                {"source_row": 9, "entry_url": "https://half.test", "domain": "half.test",
                 "status": "running", "error_code": None, "detail": {},
                 "updated_at": "2026-12-10T10:00:00"},
            ],
        }
        cp = root / "batch_checkpoint.json"
        cp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        proc = _run([sys.executable, str(EXPORT), "--checkpoint", str(cp),
                     "--out-dir", str(out), "--expect-rows", "2", "--head", "7caf1e6"])
        assert proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")
        data = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        for site in data["sites"]:
            assert site["level"] == "NOT_EXECUTED", site
            assert site["reason"] == "NOT_EXECUTED", site
        assert data["counts"].get("NOT_EXECUTED") == 2, data["counts"]
    return "pending/running → level+reason 都是 NOT_EXECUTED（不再落 L0/L1）"


def case_coverage_override() -> str:
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        cols = ["row", "url", "level", "sequence_id", "version", "status",
                "reason", "evidence", "date", "exit_ip"]
        old = root / "r6"
        new = root / "r7"
        for folder, batch, level, reason, status in (
            (old, "batch_20261208-000000_a", "L1", "PLANNED", "planned"),
            (new, "batch_20261210-000000_b", "NOT_EXECUTED", "NOT_EXECUTED", "pending"),
        ):
            folder.mkdir(parents=True)
            with (folder / "eval.csv").open("w", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh, lineterminator="\n")
                writer.writerow(cols)
                writer.writerow([1, "https://same.test", level, "", 1, status,
                                 reason, "runs/x", "2026-12-10", "1.2.3.4"])
            (folder / "eval.json").write_text(
                json.dumps({"batch_id": batch, "sites": [], "counts": {}}, ensure_ascii=False),
                encoding="utf-8")
        out = root / "coverage.csv"
        proc = _run([sys.executable, str(COVERAGE), "--eval", str(old),
                     "--eval", str(new), "--out", str(out)])
        log = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode == 0, log
        rows = list(csv.DictReader(out.open(encoding="utf-8")))
        assert len(rows) == 1 and rows[0]["seq"] == "1", rows
        assert rows[0]["level"] == "NOT_EXECUTED", rows
        assert "unique_seq=1" in log, log
        assert "NOT_EXECUTED" in log, log
    return "同一 seq：后一批（R7 NOT_EXECUTED）覆盖前一批 L1；unique_seq=1"


def main() -> int:
    with _Server() as server, SessionManager() as manager:
        base = server.base
        check("T21 入口条件 element_present + 超时", lambda: case_entry_present_condition(manager, base))
        check("T21 可见输入框仍能通过", lambda: case_entry_present_passes_when_visible(manager, base))
        check("T21 重观察补提交", lambda: case_reobserve_finds_submit(manager, base))
        check("T21 关闭重观察保持旧行为", lambda: case_reobserve_disabled(manager, base))
        check("T21 模式卡不算提交", lambda: case_mode_card_not_submit(manager, base))
        check("T21 链接排除规则", lambda: case_link_exclusion_rules(manager, base))
        check("T21 整页采集拒绝 dashboard/社交", lambda: case_link_extract_rejects_dashboard(manager, base))
        check("T21 导出 direct_fetch", case_export_direct_fetch)
        check("T21 未执行记为 NOT_EXECUTED", case_export_not_executed)
        check("T21 覆盖：后批覆盖前批", case_coverage_override)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

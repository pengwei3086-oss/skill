"""T22 回归（补跑前）：提交判据统一、文件框入口条件、超时单位、reobserve 留痕、导出 note。

R7 重测（23 站）暴露的五类问题：

1. **F-R7-07 规划与护栏判据不一致**：规划期看「容器邻近」（`sbNearFile`：父/祖父里有
   文件框），执行期只看「几何邻近」（300/600px）。`securetransfer.fr` / `share2file.com` /
   `khamli.com` 这类「无 `<form>` + 竖向堆叠」的 SPA 规划放行、执行拒点，三站凑齐就
   触发停批规则，把整批打断了。
2. **F-R7-09 文件框仍等可见**：`wdfiles.ru` 的 `#add_files_btn` 被自定义按钮盖住，
   快照判“可见”→ 入口等 `element_visible` 45s 也不成立（`set_input_files` 本不要求可见）。
3. **F-R7-06 CLI 超时单位**：`--nav-timeout 45000` 被当成 45000 秒（12.5h），
   plan 校验器判“单步/累计越界”→ 23 站全部 `INVALID_PLAN`。
4. **F-R7-08 reobserve 无留痕**：`execution.json` 是白名单，批次明细也没有，
   现场看不出重观察到底跑没跑。
5. **F-R7-10 `detail.note` 不落 eval.json**：结论理由只能回 checkpoint 翻。

覆盖（全部本地 fixture，不联网）：

1. `can_submit` 与执行期 `_submit_form_ok` 对同一组输入结果一致（真的共用一个函数）；
2. 无 form + 几何远（CTA 在首屏下）→ 规划 `submit_strategy=none` + `submit_rejected=FORM_MISMATCH_RISK`；
3. 无 form + 几何近 → 照常规划 submit，不留 `submit_rejected`；
4. 联系/反馈表单（form 内 0 文件框）→ 不选 submit，`submit_rejected=FORM_HAS_NO_FILE`；
5. 隐藏文件框 → 入口条件 `element_present`，且该条件在隐藏 input 上通过；
6. 超时 >600 按毫秒解释并告警；≤600 按秒换算；help 写清单位；生效值写进批次 options；
7. 容器近但几何远（800px 间隔）→ 规划与护栏**都放行**（旧执行期只看几何，必拒）；
8. reobserve 写进 `evidence/execution.json`；
9. `_detail_from_upload` 把 reobserve 带进批次明细；
10. eval.json 带 `detail.note`；没有 note 时是空串且字段存在。

运行：python -m training.tests.check_t22
"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training.analyzer import _pick_submit, plan_upload
from training.browser import SessionManager
from training.config import CONFIG
from training.executor import (
    TestFile,
    _submit_form_ok,
    execute_sequence,
)
from training.models import Condition, OperationSequence, OperationStep
from training.plan_validator import CandidateSet
from training.submit_policy import can_submit
from training.tests.check_t11 import check, RESULTS  # noqa: E402
from training.train import _apply_timeouts, _detail_from_upload, build_parser  # noqa: E402

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
EXPORT = SCRIPTS / "export_eval.py"


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #
FIXTURES = {
    # 无 form：CTA 在文件框下方 700px（几何远，容器也不近）——securetransfer 的形态
    "/far.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Far CTA</title></head><body>
<div id="hero" style="height:700px"><input id="f" type="file"></div>
<button id="send" style="margin-left:700px">Send files</button>
</body></html>""",
    # 无 form：按钮紧跟文件框（几何近）
    "/near.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Near CTA</title></head><body>
<div><input id="f" type="file"><button id="send">Send files</button></div>
</body></html>""",
    # 表单里没有文件框（不是联系/反馈类，避免被 T17 的联系表单规则先排掉）
    "/no-file-form.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Album form</title></head><body>
<input id="f" type="file">
<form id="c"><input name="title" placeholder="Album title">
<button type="submit" id="csend">Save album</button></form>
</body></html>""",
    # 隐藏文件框 + 自定义按钮（wdfiles 的形态：input 不可见，站点用 label 触发）
    "/cover.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Covered input</title></head><body>
<input id="pick" type="file" style="display:none">
<button id="choose" type="button">Выбрать файл</button>
</body></html>""",
    # 容器近但几何远：按钮在 #box 里，文件框也在 #box 里，中间隔 800px
    "/boxed.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Boxed</title></head><body>
<div id="box"><input id="f" type="file"><div id="spacer" style="height:800px"></div>
<button id="send" type="button">Send files</button></div>
</body></html>""",
    # 选完文件才出现提交按钮；用计数器证明只选了一次文件
    "/reob.html": """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Reobserve</title></head><body>
<div id="zone"><input id="f" type="file">
<button id="go" style="display:none">Upload file</button></div>
<script>window.__changes = 0;
document.getElementById('f').addEventListener('change', function () {
  window.__changes += 1; document.getElementById('go').style.display = 'inline-block';
});</script>
</body></html>""",
}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = FIXTURES.get(self.path.split("?")[0])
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
# 1 判据唯一
# --------------------------------------------------------------------------- #
def case_can_submit_is_shared() -> str:
    """规划期 can_submit 与执行期 _submit_form_ok 必须同结论（同一个函数）。"""
    combos = [
        # (has_form, form_has_file, near_file, near_geom, 期望)
        (True, 1, False, False, True),    # 表单里有文件框
        (True, 0, True, True, False),     # 联系/反馈表单：表单里 0 文件框，邻近也不算
        (False, 0, True, False, True),    # 无 form，容器邻近
        (False, 0, False, True, True),    # 无 form，几何邻近
        (False, 0, False, False, False),  # 无 form，两者都不近 → 拒
    ]
    for has_form, fhf, near, geom, expect in combos:
        ok, why = can_submit(has_form=has_form, form_has_file=fhf, near_file=near, near_geom=geom)
        guard = _submit_form_ok({
            "has_form": has_form, "form_has_file": fhf,
            "near_file": near, "near_geom": geom,
        })
        assert ok is expect, (has_form, fhf, near, geom, ok, why)
        assert guard is expect, ("guard 与 can_submit 不一致", has_form, fhf, near, geom, guard)
        if not expect:
            assert why, "拒绝必须给原因码"
    return "5 组输入：can_submit 与执行期 _submit_form_ok 结论一致（含联系表单 0 文件框拒绝）"


# --------------------------------------------------------------------------- #
# 2-4 规划期不再放行「护栏必拒」的提交
# --------------------------------------------------------------------------- #
def _plan(manager, base, path):
    session = manager.open(base + path)
    snapshot = session.observe(settle=True)
    outcome = plan_upload(site_url=base + path, domain="t22.test", snapshot=snapshot)
    return session, snapshot, outcome


def case_plan_rejects_far_cta(manager, base) -> str:
    _, snapshot, outcome = _plan(manager, base, "/far.html")
    assert outcome.seq is not None, outcome.rule_error
    assert outcome.details.get("submit_strategy") == "none", outcome.details
    assert outcome.details.get("submit_rejected") == "FORM_MISMATCH_RISK", outcome.details
    assert not any(s.action == "click" for s in outcome.seq.steps), "不应规划点击"
    return "无 form + 700px 远：submit_strategy=none、submit_rejected=FORM_MISMATCH_RISK"


def case_plan_accepts_near_cta(manager, base) -> str:
    _, snapshot, outcome = _plan(manager, base, "/near.html")
    assert outcome.seq is not None, outcome.rule_error
    assert outcome.details.get("submit_strategy") == "submit", outcome.details
    assert "submit_rejected" not in outcome.details, outcome.details
    assert any(s.action == "click" and s.selector == "#send" for s in outcome.seq.steps)
    return "无 form + 紧邻文件框：仍规划 submit（#send），不误记 submit_rejected"


def case_plan_rejects_contact_form(manager, base) -> str:
    """form 里 0 个文件框 → 这个 submit 提交的是别的东西（T17/T22 共同结论）。"""
    _, snapshot, outcome = _plan(manager, base, "/no-file-form.html")
    assert outcome.seq is not None, outcome.rule_error
    assert outcome.details.get("submit_strategy") != "submit", outcome.details
    assert outcome.details.get("submit_rejected") == "FORM_HAS_NO_FILE", outcome.details
    picked = _pick_submit(CandidateSet.from_snapshot(snapshot, "upload"))
    assert picked is None, picked.selector if picked else picked
    return "表单里 0 文件框 → 不当提交：submit_rejected=FORM_HAS_NO_FILE，_pick_submit=None"


# --------------------------------------------------------------------------- #
# 5 文件框入口条件
# --------------------------------------------------------------------------- #
def case_hidden_input_uses_present(manager, base) -> str:
    old = CONFIG.get("nav_timeout_ms")
    try:
        CONFIG["nav_timeout_ms"] = 45_000
        session, snapshot, outcome = _plan(manager, base, "/cover.html")
        assert snapshot.file_inputs_total == 1, snapshot.file_inputs_total
        assert snapshot.file_inputs_visible == 0, snapshot.file_inputs_visible
        assert outcome.seq is not None, outcome.rule_error
        nav = outcome.seq.steps[0]
        assert nav.expected.type == "element_present", nav.expected.type
        assert nav.expected.target == "#pick", nav.expected.target
    finally:
        CONFIG["nav_timeout_ms"] = old

    # 条件本身必须能在「隐藏 input」上立刻通过（旧 element_visible 会等满超时）
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        (tmp / "f.bin").write_bytes(b"x")
        session = manager.open(base + "/cover.html")
        seq = OperationSequence(
            site_url=base + "/cover.html", domain="t22.test", seq_type="upload",
            variables=["ENTRY_URL"],
            steps=[OperationStep(step=1, action="navigate", value=base + "/cover.html",
                                 timeout_ms=3_000,
                                 expected=Condition("element_present", target="#pick",
                                                    timeout_ms=2_000))],
        )
        result = execute_sequence(seq, {"ENTRY_URL": base + "/cover.html",
                                        "DOWNLOAD_DIR": str(tmp), "TEST_FILE": str(tmp / "f.bin")},
                                  session, entry_url=base + "/cover.html")
    assert result.ok, result.error
    return "隐藏文件框：入口条件 element_present(#pick)，2s 内通过（旧 element_visible 必超时）"


# --------------------------------------------------------------------------- #
# 6 超时单位与生效值
# --------------------------------------------------------------------------- #
def case_timeout_unit_hint() -> str:
    keep = {k: CONFIG.get(k) for k in
            ("nav_timeout_ms", "page_timeout_ms", "effective_nav_ms",
             "effective_page_ms", "effective_link_ms", "effective_download_ms")}
    try:
        # >600 → 按毫秒解释，并告警
        args = SimpleNamespace(nav_timeout=45000, page_timeout=25000,
                               link_timeout=45, download_timeout=60)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            eff = _apply_timeouts(args)
        warn = buf.getvalue()
        assert eff["effective_nav_ms"] == 45_000, eff
        assert eff["effective_page_ms"] == 25_000, eff
        assert abs(args.nav_timeout - 45.0) < 1e-6, args.nav_timeout
        assert "毫秒" in warn and "--nav-timeout" in warn and "--page-timeout" in warn, warn
        assert CONFIG["effective_nav_ms"] == 45_000, CONFIG["effective_nav_ms"]

        # ≤600 → 按秒换算，不告警
        args2 = SimpleNamespace(nav_timeout=45, page_timeout=25,
                                link_timeout=45, download_timeout=60)
        buf2 = io.StringIO()
        with contextlib.redirect_stderr(buf2):
            eff2 = _apply_timeouts(args2)
        assert eff2["effective_nav_ms"] == 45_000, eff2
        assert warn.strip() and not buf2.getvalue().strip(), buf2.getvalue()
        assert eff2["effective_link_ms"] == 45_000 and eff2["effective_download_ms"] == 60_000, eff2

        # help 必须写清单位（只看选项区的定义行，usage 段里的占位符不算）
        lines = build_parser().format_help().splitlines()
        for flag in ("--nav-timeout", "--page-timeout", "--link-timeout", "--download-timeout"):
            idx = next(
                i for i, line in enumerate(lines)
                if line.startswith("  " + flag) and not line.lstrip().startswith("[")
            )
            block = "\n".join(lines[idx:idx + 4])
            assert "秒" in block, (flag, block)
    finally:
        for k, v in keep.items():
            if v is None:
                CONFIG.pop(k, None)
            else:
                CONFIG[k] = v
    return "45000/25000 → 45000/25000ms + 告警；45/25 → 同样 ms 且不告警；help 写明秒"


# --------------------------------------------------------------------------- #
# 7 容器近但几何远：规划与护栏都放行
# --------------------------------------------------------------------------- #
def case_container_near_passes_guard(manager, base) -> str:
    session, snapshot, outcome = _plan(manager, base, "/boxed.html")
    assert outcome.seq is not None, outcome.rule_error
    assert outcome.details.get("submit_strategy") == "submit", outcome.details
    result = _exec_upload(session, base + "/boxed.html", "#send")
    assert result.ok, result.error
    return "容器近 + 800px 几何远：规划 submit 且护栏放行（旧执行期只看几何，必 SUBMIT_FORM_MISMATCH）"


def _exec_upload(session, url: str, click_selector: str, *, allow_reobserve: bool = False,
                 evidence_dir: Path | None = None):
    tmp = Path(tempfile.mkdtemp())
    test_file = tmp / "probe.txt"
    test_file.write_bytes(b"probe")
    tf = TestFile(path=str(test_file), filename="probe.txt", size_bytes=5,
                  sha256="0" * 64, token="")
    seq = OperationSequence(
        site_url=url, domain="t22.test", seq_type="upload",
        variables=["ENTRY_URL", "TEST_FILE"],
        steps=[
            OperationStep(step=1, action="navigate", value=url, timeout_ms=5_000,
                          expected=Condition("element_present", target="#f", timeout_ms=5_000)),
            OperationStep(step=2, action="upload_file", selector="#f", value="<TEST_FILE>",
                          timeout_ms=5_000),
            OperationStep(step=3, action="click", selector=click_selector,
                          params={"submit_guard": True}, timeout_ms=3_000),
        ],
    )
    return execute_sequence(
        seq, {"TEST_FILE": str(test_file), "ENTRY_URL": url, "DOWNLOAD_DIR": str(tmp / "dl")},
        session, entry_url=url, test_file=tf, evidence_dir=evidence_dir,
        allow_reobserve=allow_reobserve,
    )


# --------------------------------------------------------------------------- #
# 8-9 reobserve 留痕
# --------------------------------------------------------------------------- #
def case_reobserve_in_evidence(manager, base) -> str:
    with tempfile.TemporaryDirectory() as tmpdir:
        ev = Path(tmpdir) / "ev"
        session = manager.open(base + "/reob.html")
        result = _exec_upload(session, base + "/reob.html", "#old-submit",
                              allow_reobserve=True, evidence_dir=ev)
        changes = session.page.evaluate("() => window.__changes")
        payload = json.loads((ev / "execution.json").read_text(encoding="utf-8"))
    assert result.ok, result.error
    assert payload.get("reobserve", {}).get("to") == "#go", payload.get("reobserve")
    # 计划里的 #old-submit 根本不存在 → 触发原因是 missing；若存在但不属于上传表单则是 mismatch
    assert payload["reobserve"].get("reason") in ("missing", "mismatch"), payload["reobserve"]
    assert changes == 1, f"重观察不得二次选文件，change 事件应=1，实际={changes}"
    reason = payload["reobserve"].get("reason")
    return f"reobserve 写进 execution.json（#old-submit → #go，reason={reason}），change=1"


def case_batch_detail_carries_reobserve() -> str:
    up = {"execution": {"reobserve": {"from": "#old", "to": "#go", "reason": "missing"}},
          "planning": {"submit_strategy": "submit"}}
    detail = _detail_from_upload({"attempt": 1}, up)
    assert detail.get("reobserve", {}).get("to") == "#go", detail
    assert detail.get("planning") == {"submit_strategy": "submit"}, detail
    empty = _detail_from_upload({"attempt": 1}, {"execution": {"reobserve": {}}})
    assert "reobserve" not in empty, empty
    return "批次明细带 reobserve（空记录不写 key）；planning 照旧并入"


# --------------------------------------------------------------------------- #
# 10 导出 note
# --------------------------------------------------------------------------- #
def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=180)


def case_export_note() -> str:
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        payload = {
            "batch_id": "batch_t22_a", "head": "da12c3e", "mode": "full",
            "updated_at": "2026-12-10T13:00:00",
            "items": [
                {"source_row": 22, "entry_url": "https://note.test", "domain": "note.test",
                 "status": "succeeded", "error_code": "OK",
                 "detail": {"level": "L3-T", "reason": "OK",
                            "note": "下载 2048B，sha256 一致；证据 download/file-verification.json"},
                 "updated_at": "2026-12-10T13:00:00"},
                # 有证据目录的行：note 才可能是空串（没证据时 note 会带 evidence_missing=true）
                {"source_row": 23, "entry_url": "https://nonote.test", "domain": "nonote.test",
                 "status": "failed", "error_code": "TIMEOUT",
                 "detail": {"evidence_dir": str(root / "ev" / "nonote.test")},
                 "updated_at": "2026-12-10T13:00:00"},
            ],
        }
        (root / "ev" / "nonote.test").mkdir(parents=True, exist_ok=True)
        cp = root / "batch_checkpoint.json"
        cp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        out = root / "out"
        proc = _run([sys.executable, str(EXPORT), "--checkpoint", str(cp),
                     "--out-dir", str(out), "--expect-rows", "2", "--head", "da12c3e"])
        assert proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")
        data = json.loads((out / "eval.json").read_text(encoding="utf-8"))
        sites = {s["url"]: s for s in data["sites"]}
        assert "sha256 一致" in (sites["https://note.test"].get("note") or ""), sites["https://note.test"]
        assert sites["https://nonote.test"].get("note") == "", sites["https://nonote.test"]
        assert "note" in sites["https://nonote.test"], "note 字段必须始终存在"
    return "eval.json：detail.note 原样带出；没有 note 时为空串且字段存在"


def main() -> int:
    try:
        with _Server() as server, SessionManager() as manager:
            base = server.base
            check("T22 判据唯一（can_submit = 护栏）", case_can_submit_is_shared)
            check("T22 无 form + 远距 CTA → 不选 submit", lambda: case_plan_rejects_far_cta(manager, base))
            check("T22 无 form + 邻近 CTA → 仍选 submit", lambda: case_plan_accepts_near_cta(manager, base))
            check("T22 联系表单不选 submit", lambda: case_plan_rejects_contact_form(manager, base))
            check("T22 隐藏文件框 → element_present", lambda: case_hidden_input_uses_present(manager, base))
            check("T22 容器近 + 几何远均放行", lambda: case_container_near_passes_guard(manager, base))
            check("T22 超时单位与生效值", case_timeout_unit_hint)
            check("T22 reobserve 落 execution.json", lambda: case_reobserve_in_evidence(manager, base))
            check("T22 批次明细带 reobserve", case_batch_detail_carries_reobserve)
            check("T22 导出带 detail.note", case_export_note)
    finally:
        pass
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

"""Step4 验收自测：规则规划、内页导航、多步流程、LLM 校验降级、语言样例。

覆盖 todo_training.md Step4 的验收点：

1. 简单站点能生成上传计划，关键步骤带可执行预期条件；
2. 首页没有文件框时，能做一次站内导航进入上传页，并在新页面上重新观察后规划；
3. 选中文件后才出现的按钮，能被探索流程捕捉并写进计划；
4. 没有真实下载入口时，`navigate + verify` 被判为无效下载计划；有真实入口时才生成下载计划；
5. 非法动作、编造定位器、错误参数、超长计划、代码片段都会被拒绝；
6. LLM 返回合法计划时采用；返回非法计划时降级到规则，并分别记录模型失败原因；
7. 英语/俄语/阿拉伯语/法语/西班牙语样例的语言判断与依据；
8. 规则与 LLM 产出同一种数据结构。

运行（项目根目录）：

    python -m training.tests.check_planner

不联网：LLM 用注入的假客户端，样例站点由本地 HTTP 服务提供。
"""

from __future__ import annotations

import http.server
import json
import socketserver
import sys
import tempfile
import threading
import traceback
from functools import partial
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training.analyzer import detect_language, plan_download, plan_upload
from training.browser import PageSnapshot, SessionManager
from training.models import Condition, OperationSequence, OperationStep
from training.plan_validator import CandidateSet, validate_plan

FIXTURES = Path(__file__).resolve().parent / "fixtures"
RESULTS: list[tuple[str, bool, str]] = []


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass


def _serve() -> tuple[socketserver.ThreadingTCPServer, str]:
    handler = partial(_QuietHandler, directory=str(FIXTURES))
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, detail or ""))
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} — {type(exc).__name__}: {exc}")
        traceback.print_exc(limit=3)


def _seq(seq_type: str, steps: list[OperationStep]) -> OperationSequence:
    """构造测试用次序表，并补齐 variables，避免无关的占位符报错干扰断言。"""
    seq = OperationSequence(site_url="x", domain="x", seq_type=seq_type, steps=steps)
    seq.variables = seq.declared_variables()
    return seq


def _sample(tmp: Path) -> Path:
    path = tmp / "step4-sample.txt"
    path.write_bytes(b"step4 payload\n")
    return path


# --------------------------------------------------------------------------- #
# 规则
# --------------------------------------------------------------------------- #
def case_rule_simple(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        snapshot = session.observe(settle=True)
        outcome = plan_upload(
            site_url=base + "/plan_simple.html",
            domain="127.0.0.1",
            snapshot=snapshot,
            session=session,
        )
        assert outcome.seq is not None, outcome.rule_error or outcome.skip_reason
        assert outcome.source == "rule", outcome.source
        steps = outcome.seq.steps
        actions = [s.action for s in steps]
        assert actions[0] == "navigate", actions
        assert "upload_file" in actions, actions
        assert "extract_link" in actions, actions
        # T22（F-R7-09）：入口条件对**文件框**一律 element_present（不论快照可见性）——
        # set_input_files 不要求可见，`wdfiles.ru` 的「可见但被盖住」正是不该等 visible 的反例。
        # 这是规则变更（不是放宽断言）：隐藏文件框由 check_t22 单独覆盖。
        assert steps[0].expected is not None and steps[0].expected.type == "element_present", \
            steps[0].expected.type if steps[0].expected else None
        assert all(s.timeout_ms > 0 for s in steps), [(s.step, s.timeout_ms) for s in steps]
        assert outcome.seq.variables and "SHARE_URL" in outcome.seq.variables, outcome.seq.variables
        return "步骤: " + " → ".join(actions)
    finally:
        session.close()


def case_picker_not_submit(manager: SessionManager, base: str) -> str:
    """「选择文件」按钮只是打开文件框，不能当成提交步骤。"""
    session = manager.open(base + "/plan_picker_only.html")
    try:
        snapshot = session.observe(settle=True)
        outcome = plan_upload(
            site_url=base + "/plan_picker_only.html",
            domain="127.0.0.1",
            snapshot=snapshot,
            session=session,
        )
        assert outcome.seq is not None, outcome.rule_error or outcome.skip_reason
        actions = [s.action for s in outcome.seq.steps]
        assert "click" not in actions, actions
        # 没有链接框时，导出的上传表也必须自带「提取分享链接」，否则不自包含
        assert actions[-1] == "extract_link", actions
        assert outcome.seq.steps[-1].value == "SHARE_URL", outcome.seq.steps[-1].value
        assert "SHARE_URL" in outcome.seq.variables, outcome.seq.variables
        return "步骤: " + " → ".join(actions)
    finally:
        session.close()


def case_inner_entry_condition(manager: SessionManager, base: str) -> str:
    """入口步的预期条件必须来自「导航前」的首页，而不是导航后的上传页。"""
    session = manager.open(base + "/plan_inner_home.html")
    try:
        snapshot = session.observe(settle=True)
        home_selectors = {
            c.selector for c in CandidateSet.from_snapshot(snapshot, "upload").candidates
        }
        outcome = plan_upload(
            site_url=base + "/plan_inner_home.html",
            domain="127.0.0.1",
            snapshot=snapshot,
            session=session,
        )
        assert outcome.seq is not None, outcome.rule_error or outcome.skip_reason
        first = outcome.seq.steps[0]
        assert first.action == "navigate", first.action
        condition = first.expected
        assert condition is not None, "入口步没有预期条件"
        if condition.type == "element_visible":
            assert condition.target in home_selectors, (
                f"入口条件指向了首页不存在的控件: {condition.target}"
            )
        assert "plan_inner_upload" not in (first.note or ""), (
            f"入口步备注写成了内页地址: {first.note}"
        )
        return f"入口条件 {condition.type} {condition.target or condition.value}"
    finally:
        session.close()


def case_reject_literal_download_url(manager: SessionManager, base: str) -> str:
    """无选择器时，download 的直链必须来自变量；字面 URL 一律拒绝。"""
    session = manager.open(base + "/plan_download_share.html")
    try:
        _, candidates = _candidate_set(session)
        seq = _seq("download", [
            OperationStep(1, "navigate", value="<SHARE_URL>"),
            OperationStep(2, "download", value="http://127.0.0.1:1/secret"),
            OperationStep(3, "verify", expected=Condition("hash_matches", value="<ORIGINAL_SHA256>")),
        ])
        problems = validate_plan(seq, candidates, allowed_urls=set(candidates.pages))
        assert any("不接受字面 URL" in p for p in problems), problems
        return problems[0]
    finally:
        session.close()


def case_accept_share_variable_download(manager: SessionManager, base: str) -> str:
    """合法的变量直链 <SHARE_URL> 必须被放行（此前会被误判为缺少直链）。"""
    session = manager.open(base + "/plan_download_share.html")
    try:
        _, candidates = _candidate_set(session)
        seq = _seq("download", [
            OperationStep(1, "navigate", value="<SHARE_URL>"),
            OperationStep(2, "download", value="<SHARE_URL>",
                         params={"save_to": "DOWNLOAD_DIR"}),
            OperationStep(3, "verify", expected=Condition("file_exists", value="<DOWNLOADED_FILE>")),
            OperationStep(4, "verify", expected=Condition("hash_matches", value="<ORIGINAL_SHA256>")),
        ])
        problems = validate_plan(seq, candidates, allowed_urls=set(candidates.pages))
        assert not problems, problems
        return "变量直链下载计划通过校验"
    finally:
        session.close()


def case_inner_navigation(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_inner_home.html")
    try:
        snapshot = session.observe(settle=True)
        assert not snapshot.file_inputs, "首页不应该有文件框"
        outcome = plan_upload(
            site_url=base + "/plan_inner_home.html",
            domain="127.0.0.1",
            snapshot=snapshot,
            session=session,
        )
        assert outcome.seq is not None, outcome.rule_error or outcome.skip_reason
        assert outcome.navigation, "没有记录站内导航"
        actions = [s.action for s in outcome.seq.steps]
        assert actions[:2] == ["navigate", "click"], actions
        assert "upload_file" in actions, actions
        # 上传步骤必须来自跳转后的页面，而不是首页快照
        upload_step = next(s for s in outcome.seq.steps if s.action == "upload_file")
        assert upload_step.selector == "#inner-file", upload_step.selector
        assert outcome.navigation[0]["to"].endswith("plan_inner_upload.html")
        return f"首页 → {outcome.navigation[0]['to'].split('/')[-1]}，步骤: {' → '.join(actions)}"
    finally:
        session.close()


def case_multistep(manager: SessionManager, base: str, sample: Path) -> str:
    session = manager.open(base + "/plan_multistep.html")
    try:
        snapshot = session.observe(settle=True)
        before = [c for c in snapshot.controls if c.text == "Start upload"]
        assert before and not before[0].visible, "按钮初始应不可见"

        outcome = plan_upload(
            site_url=base + "/plan_multistep.html",
            domain="127.0.0.1",
            snapshot=snapshot,
            session=session,
            test_file=str(sample),
            explore=True,
        )
        assert outcome.seq is not None, outcome.rule_error or outcome.skip_reason
        assert outcome.details.get("appeared_after_select"), outcome.details
        clicks = [s for s in outcome.seq.steps if s.action == "click"]
        assert clicks and "文件选中后出现" in clicks[-1].note, [s.note for s in clicks]
        assert clicks[-1].selector == "#start-upload", clicks[-1].selector
        return f"捕捉到选择后出现的按钮: {clicks[-1].selector}"
    finally:
        session.close()


def case_download_needs_share(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        snapshot = session.observe(settle=True)
        outcome = plan_download(
            site_url=base + "/plan_simple.html", domain="127.0.0.1", snapshot=snapshot, share_url=""
        )
        assert outcome.seq is None and outcome.skip_reason == "DOWNLOAD_NEEDS_SHARE_PAGE", (
            outcome.skip_reason
        )
        return "首页阶段不生成下载计划"
    finally:
        session.close()


def case_download_real_entry(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_download_share.html")
    try:
        snapshot = session.observe(settle=True)
        share = base + "/plan_download_share.html"
        outcome = plan_download(
            site_url=share, domain="127.0.0.1", snapshot=snapshot, share_url=share
        )
        assert outcome.seq is not None, outcome.rule_error or outcome.skip_reason
        actions = [s.action for s in outcome.seq.steps]
        assert actions == ["navigate", "download", "verify", "verify"], actions
        assert outcome.seq.steps[0].value == "<SHARE_URL>"
        expected = [s.expected.type for s in outcome.seq.steps if s.expected]
        assert "download_started" in expected and "hash_matches" in expected, expected
        return "步骤: " + " → ".join(actions)
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 校验拒绝
# --------------------------------------------------------------------------- #
def _candidate_set(session) -> tuple[PageSnapshot, CandidateSet]:
    snapshot = session.observe(settle=True)
    return snapshot, CandidateSet.from_snapshot(snapshot, "upload")


def case_reject_illegal_action(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        _, candidates = _candidate_set(session)
        seq = _seq("upload", [
            OperationStep(1, "navigate", value="<ENTRY_URL>"),
            OperationStep(2, "run_js", selector="#file", value="alert(1)"),
            OperationStep(3, "upload_file", selector="#file", value="<TEST_FILE>"),
        ])
        problems = validate_plan(seq, candidates, allowed_urls=set(candidates.pages))
        assert any("动作不在白名单" in p for p in problems), problems
        return problems[0]
    finally:
        session.close()


def case_reject_fabricated_selector(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        _, candidates = _candidate_set(session)
        seq = _seq("upload", [
            OperationStep(1, "navigate", value="<ENTRY_URL>"),
            OperationStep(2, "upload_file", selector="#file", value="<TEST_FILE>"),
            OperationStep(3, "click", selector="#not-in-page"),
        ])
        problems = validate_plan(seq, candidates, allowed_urls=set(candidates.pages))
        assert any("编造定位器" in p for p in problems), problems
        return problems[0]
    finally:
        session.close()


def case_reject_bad_params(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        _, candidates = _candidate_set(session)
        seq = _seq("upload", [
            OperationStep(1, "navigate", value="<ENTRY_URL>"),
            OperationStep(2, "upload_file", selector="#file", value="<TEST_FILE>",
                          params={"evil": True, "multiple": "yes"}),
        ])
        problems = validate_plan(seq, candidates, allowed_urls=set(candidates.pages))
        assert any("不支持参数" in p for p in problems), problems
        assert any("multiple" in p and "类型" in p for p in problems), problems
        return " / ".join(problems[:2])
    finally:
        session.close()


def case_reject_overlong(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        _, candidates = _candidate_set(session)
        steps = [OperationStep(1, "navigate", value="<ENTRY_URL>")]
        steps += [OperationStep(i, "wait", timeout_ms=1000) for i in range(2, 16)]
        seq = _seq("upload", steps)
        problems = validate_plan(seq, candidates, allowed_urls=set(candidates.pages))
        assert any("超过上限" in p for p in problems), problems
        return problems[0]
    finally:
        session.close()


def case_reject_code_payload(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        _, candidates = _candidate_set(session)
        seq = _seq("upload", [
            OperationStep(1, "navigate", value="<ENTRY_URL>"),
            OperationStep(2, "fill", selector="#share-link", value="() => document.cookie"),
            OperationStep(3, "upload_file", selector="#file", value="<TEST_FILE>"),
        ])
        problems = validate_plan(seq, candidates, allowed_urls=set(candidates.pages))
        assert any("疑似代码" in p for p in problems), problems
        return problems[0]
    finally:
        session.close()


def case_reject_fake_download(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        _, candidates = _candidate_set(session)
        seq = _seq("download", [
            OperationStep(1, "navigate", value="<SHARE_URL>"),
            OperationStep(2, "verify", expected=Condition("hash_matches", value="<ORIGINAL_SHA256>")),
        ])
        problems = validate_plan(seq, candidates, allowed_urls=set(candidates.pages))
        assert any("没有真实下载入口" in p for p in problems), problems
        return problems[0]
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# LLM
# --------------------------------------------------------------------------- #
def _fake_llm(payload: dict):
    def call(messages: list[dict]) -> str:
        call.last_messages = messages  # type: ignore[attr-defined]
        return json.dumps(payload, ensure_ascii=False)
    return call


def case_llm_valid(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        snapshot = session.observe(settle=True)
        fake = _fake_llm({
            "steps": [
                {"step": 1, "action": "upload_file", "selector": "#file", "frame": "",
                 "value": "<TEST_FILE>", "timeout_ms": 20000,
                 "expected": {"type": "element_visible", "target": "#share-link", "timeout_ms": 5000}},
                {"step": 2, "action": "click", "selector": "#upload-btn", "frame": "",
                 "timeout_ms": 20000, "expected": {"type": "url_changed", "timeout_ms": 10000}},
                {"step": 3, "action": "extract_link", "selector": "#share-link", "frame": "",
                 "value": "SHARE_URL", "timeout_ms": 5000,
                 "expected": {"type": "link_found", "target": "SHARE_URL", "timeout_ms": 5000}},
            ]
        })
        outcome = plan_upload(
            site_url=base + "/plan_simple.html",
            domain="127.0.0.1",
            snapshot=snapshot,
            session=session,
            llm_call=fake,
        )
        assert outcome.seq is not None, outcome.llm_error
        assert outcome.source == "llm", outcome.source
        assert outcome.seq.steps[0].action == "navigate"  # 入口步骤由我们补
        assert any(s.action == "extract_link" for s in outcome.seq.steps)
        messages = fake.last_messages  # type: ignore[attr-defined]
        user = messages[-1]["content"]
        assert "candidates" in user and "#file" in user, user[:200]
        assert "executed" in user and "last_failure" in user
        return f"模型步骤 {len(outcome.seq.steps) - 1} 步 + 入口导航 1 步"
    finally:
        session.close()


def case_llm_invalid_falls_back(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        snapshot = session.observe(settle=True)
        fake = _fake_llm({
            "steps": [
                {"step": 1, "action": "eval_js", "selector": "#file", "value": "alert(1)"},
            ]
        })
        outcome = plan_upload(
            site_url=base + "/plan_simple.html",
            domain="127.0.0.1",
            snapshot=snapshot,
            session=session,
            llm_call=fake,
            last_failure="上次点击后超时",
        )
        assert outcome.seq is not None, outcome.rule_error
        assert outcome.source == "rule_fallback", outcome.source
        assert outcome.llm_error, "没有记录模型失败原因"
        assert "白名单" in outcome.llm_error or "校验" in outcome.llm_error, outcome.llm_error
        assert outcome.seq.source == "rule"
        assert "LLM 未采用" in (outcome.seq.note or ""), outcome.seq.note
        return f"降级原因: {outcome.llm_error[:60]}"
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 语言
# --------------------------------------------------------------------------- #
def case_languages(manager: SessionManager, base: str) -> str:
    expected = {
        "lang_en.html": ("en", "lang=en"),
        "lang_ru.html": ("ru", "西里尔"),
        "lang_ar.html": ("ar", "阿拉伯"),
        "lang_fr.html": ("fr", "lang=fr"),
        "lang_es.html": ("es", "lang=es"),
    }
    found: list[str] = []
    for name, (code, marker) in expected.items():
        session = manager.open(base + "/" + name)
        try:
            snapshot = session.observe(settle=True)
            detected, evidence = detect_language(snapshot)
            assert detected == code, f"{name}: 期望 {code}，实际 {detected}（{evidence}）"
            assert marker in evidence, f"{name}: 依据不含 {marker}: {evidence}"
            # 没有 lang 属性的样例必须靠文案判断，证明确实读了页面内容
            if name == "lang_ru.html":
                assert snapshot.lang == "", snapshot.lang
            found.append(f"{name.split('_')[1].split('.')[0]}={detected}")
        finally:
            session.close()
    return "语言: " + ", ".join(found)


def case_reject_llm_step_numbers(manager: SessionManager, base: str) -> str:
    """模型给的步骤号乱序时必须被判非法，而不是被重编号掩盖。"""
    session = manager.open(base + "/plan_simple.html")
    try:
        snapshot = session.observe(settle=True)
        fake = _fake_llm({"steps": [
            {"step": 7, "action": "upload_file", "selector": "#file", "value": "<TEST_FILE>"},
            {"step": 3, "action": "click", "selector": "#upload-btn"},
        ]})
        outcome = plan_upload(
            site_url=base + "/plan_simple.html",
            domain="127.0.0.1",
            snapshot=snapshot,
            session=session,
            llm_call=fake,
        )
        assert outcome.source == "rule_fallback", outcome.source
        assert "步骤号" in (outcome.llm_error or ""), outcome.llm_error
        return f"降级原因: {outcome.llm_error[:60]}"
    finally:
        session.close()


def case_same_structure(manager: SessionManager, base: str) -> str:
    session = manager.open(base + "/plan_simple.html")
    try:
        snapshot = session.observe(settle=True)
        rule = plan_upload(site_url=base + "/plan_simple.html", domain="127.0.0.1",
                           snapshot=snapshot, session=session)
        fake = _fake_llm({"steps": [
            {"step": 1, "action": "upload_file", "selector": "#file", "frame": "",
             "value": "<TEST_FILE>", "timeout_ms": 20000},
            {"step": 2, "action": "click", "selector": "#upload-btn", "frame": "", "timeout_ms": 20000},
        ]})
        llm = plan_upload(site_url=base + "/plan_simple.html", domain="127.0.0.1",
                          snapshot=snapshot, session=session, llm_call=fake)
        assert isinstance(rule.seq, OperationSequence) and isinstance(llm.seq, OperationSequence)
        assert rule.seq.schema_version == llm.seq.schema_version == 2
        assert set(rule.seq.to_dict()) == set(llm.seq.to_dict())
        assert rule.seq.to_dict().keys() == llm.seq.to_dict().keys()
        return "两路产出字段一致（schema v2）"
    finally:
        session.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="training-step4-"))
    sample = _sample(tmp)
    httpd, base = _serve()
    manager = SessionManager()
    print(f"[环境] 样例站点 {base}，测试文件 {sample.name}\n")
    try:
        check("规则：简单上传计划", lambda: case_rule_simple(manager, base))
        check("规则：选择文件按钮不当提交", lambda: case_picker_not_submit(manager, base))
        check("规则：入口条件来自导航前首页", lambda: case_inner_entry_condition(manager, base))
        check("规则：首页 → 上传页导航", lambda: case_inner_navigation(manager, base))
        check("规则：选中后出现新按钮", lambda: case_multistep(manager, base, sample))
        check("下载：首页阶段明确跳过", lambda: case_download_needs_share(manager, base))
        check("下载：真实入口生成计划", lambda: case_download_real_entry(manager, base))
        check("拒绝：非法动作", lambda: case_reject_illegal_action(manager, base))
        check("拒绝：编造定位器", lambda: case_reject_fabricated_selector(manager, base))
        check("拒绝：错误参数", lambda: case_reject_bad_params(manager, base))
        check("拒绝：超长计划", lambda: case_reject_overlong(manager, base))
        check("拒绝：代码片段", lambda: case_reject_code_payload(manager, base))
        check("拒绝：假下载计划", lambda: case_reject_fake_download(manager, base))
        check("拒绝：字面直链下载", lambda: case_reject_literal_download_url(manager, base))
        check("接受：变量直链下载", lambda: case_accept_share_variable_download(manager, base))
        check("拒绝：模型步骤号乱序", lambda: case_reject_llm_step_numbers(manager, base))
        check("LLM：合法计划被采用", lambda: case_llm_valid(manager, base))
        check("LLM：非法计划降级到规则", lambda: case_llm_invalid_falls_back(manager, base))
        check("语言：英/俄/阿/法/西", lambda: case_languages(manager, base))
        check("结构：规则与 LLM 同构", lambda: case_same_structure(manager, base))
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

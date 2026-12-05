"""T05 回归：统一规划器接入 full / download / 重训（F11）。

覆盖：
1. 模拟模型 → `--mode full` 端到端：上传与下载计划都来自模型，仍走预算与结构校验；
2. `full` 接受已校验的上传次序表（`--plan`），下载阶段再规划；
3. 非法模型响应不执行：两次尝试后降级到规则，`llm_error` 有记录；
4. 预算超限：后续规划降级并记录预算拒绝，不中断流程；
5. 无模型 key：来源标注为 rule，不产生模型调用；
6. 回放完全不用模型：启用模型并把调用函数换成抛错桩，回放仍成功且调用数为 0；
7. 重训复用统一规划器（`run_mode=retrain_upload` 时也走模型）。

运行：python -m training.tests.check_t05
本地 HTTP 站点真实接收上传，不联网、不产生模型费用。
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import openpyxl

from training import budget, store
from training.analyzer import Planner, llm_stats, reset_llm_stats
from training.browser import SessionManager
from training.config import CONFIG, set_output_dir
from training.executor import train_upload
from training.models import Condition, OperationSequence, OperationStep
from training.replay import replay_download, replay_upload
from training.tests.upload_server import FixtureServer
from training.train import main as train_main

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, detail or ""))
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} — {type(exc).__name__}: {exc}")


class _Env:
    def __init__(self, prefix: str = "t05-") -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix=prefix)
        self.root = Path(self.tmp.name)
        self.old = dict(CONFIG)
        self.old_enabled = CONFIG.get("llm_enabled")

    def __enter__(self):
        set_output_dir(self.root / "out")
        store.init_db()
        return self

    def __exit__(self, *exc):
        CONFIG.clear()
        CONFIG.update(self.old)
        budget.configure(0)
        reset_llm_stats()
        self.tmp.cleanup()


def _xlsx(path: Path, url: str) -> Path:
    book = openpyxl.Workbook()
    book.active.append(["域名", "URL", "IP", "国家"])
    book.active.append(["example.test", url, "127.0.0.1", "本地"])
    book.save(path)
    return path


def _candidates(text: str) -> list[dict]:
    """从提示里的观察 JSON 取候选；兼容整包 payload 与逐行候选两种格式。"""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("candidates"), list):
            return [c for c in payload["candidates"] if isinstance(c, dict)]
        if isinstance(payload, dict) and "selector" in payload:
            return [payload]
    # 兜底：整段文本里可能只有一段 JSON
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            payload = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return []
        if isinstance(payload, dict) and isinstance(payload.get("candidates"), list):
            return [c for c in payload["candidates"] if isinstance(c, dict)]
    return []


def _valid_plan(messages: list[dict]) -> str:
    """按候选生成一个合法计划：下载页 → download + 两个 verify；上传页 → 选文件 + 提交。"""
    cands = _candidates(messages[-1]["content"])
    download = next((c for c in cands if "download_trigger" in c.get("roles", [])), None)
    if download:
        return json.dumps({"steps": [
            {"step": 1, "action": "download", "control_name": "下载",
             "selector": download["selector"], "params": {"save_to": "DOWNLOAD_DIR"},
             "expected": {"type": "download_started", "timeout_ms": 60000},
             "timeout_ms": 60000},
            {"step": 2, "action": "verify",
             "expected": {"type": "file_exists", "value": "<DOWNLOADED_FILE>",
                          "timeout_ms": 15000}, "timeout_ms": 15000},
            {"step": 3, "action": "verify",
             "expected": {"type": "hash_matches", "value": "<ORIGINAL_SHA256>",
                          "timeout_ms": 10000}, "timeout_ms": 10000},
        ]})

    file_input = next((c for c in cands if "file_input" in c.get("roles", [])), None)
    submit = next(
        (c for c in cands
         if c.get("type") != "file" and any(r in c.get("roles", []) for r in ("submit", "upload_trigger"))),
        None,
    )
    if not file_input:
        return json.dumps({"steps": []})
    steps = [{
        "step": 1, "action": "upload_file", "control_name": "文件输入框",
        "selector": file_input["selector"], "value": "<TEST_FILE>", "timeout_ms": 15000,
    }]
    if submit:
        steps.append({
            "step": 2, "action": "click", "control_name": "提交",
            "selector": submit["selector"], "timeout_ms": 15000,
            "expected": {"type": "element_visible", "target": "#share-link",
                         "timeout_ms": 15000, "optional": True},
        })
    steps.append({
        "step": len(steps) + 1, "action": "wait", "timeout_ms": 1500,
        "expected": {"type": "element_visible", "target": "#share-link",
                     "timeout_ms": 15000, "optional": True},
    })
    return json.dumps({"steps": steps})


def _illegal_plan(messages: list[dict]) -> str:  # noqa: ARG001
    return json.dumps({"steps": [
        {"step": 1, "action": "eval_js", "value": "document.cookie"},
    ]})


def _raise_if_called(messages: list[dict]) -> str:  # noqa: ARG001
    raise AssertionError("回放/无 key 路径不允许调用模型")


def _run_main(argv: list[str]) -> int:
    with contextlib.redirect_stdout(io.StringIO()):
        return train_main(argv)


def _latest_run(out_dir: Path) -> Path:
    return sorted((out_dir / "runs").iterdir())[-1]


def _seq_source(service_url: str, seq_type: str) -> str:
    service_id = store.find_service_id(service_url)
    seq = store.current_sequence(service_id, seq_type) if service_id else None
    return (seq.source if seq else "")


# --------------------------------------------------------------------------- #
# 1. 模拟模型 → full
# --------------------------------------------------------------------------- #
def case_model_drives_full() -> str:
    with FixtureServer() as server, _Env() as env:
        CONFIG["llm_enabled"] = True
        budget.configure(0)
        reset_llm_stats()
        url = server.base_url + "/click.html"
        xlsx = _xlsx(env.root / "in.xlsx", url)
        with patch("training.analyzer._default_llm_call", side_effect=_valid_plan):
            code = _run_main([
                "--mode", "full", "--input", str(xlsx), "--url", url,
                "--output-dir", str(env.root / "out"), "--plan-rounds", "1",
                "--link-timeout", "8", "--download-timeout", "20", "--delay", "0",
            ])
        assert code == 0, code
        summary = json.loads((_latest_run(env.root / "out") / "run_summary.json")
                             .read_text(encoding="utf-8"))
        result = summary["results"][0]
        assert result["status"] == "succeeded", result
        assert result["download"]["status"] == "succeeded", result["download"]
        assert result["planning"]["source"] == "llm", result["planning"]
        assert result["download"]["planning"]["source"] == "llm", result["download"]["planning"]
        assert _seq_source(url, "upload") == "llm"
        assert _seq_source(url, "download") == "llm"
        calls = llm_stats()
        model_calls = sum(r["planning"]["llm_calls"] for r in
                          [result, result["download"]])
        assert calls["calls"] >= 2 and model_calls >= 2, (calls, model_calls)
        assert calls["budget_rejected"] == 0
    return f"上传/下载均由模型规划；累计调用 {calls['calls']} 次，哈希通过"


def case_full_accepts_validated_plan() -> str:
    with FixtureServer() as server, _Env() as env:
        CONFIG["llm_enabled"] = False
        url = server.base_url + "/click.html"
        steps = [
            OperationStep(1, "navigate", value="<ENTRY_URL>", timeout_ms=15000),
            OperationStep(2, "upload_file", control_name="文件输入框", selector="#file",
                          value="<TEST_FILE>", timeout_ms=15000),
            OperationStep(3, "click", control_name="Upload file", selector="#upload-btn",
                          timeout_ms=15000),
            OperationStep(4, "wait", timeout_ms=1500,
                          expected=Condition("element_visible", target="#share-link",
                                             timeout_ms=15000, optional=True)),
        ]
        seq = OperationSequence(site_url=url, domain="127.0.0.1", seq_type="upload",
                                steps=steps, source="manual", status="generated")
        seq.variables = seq.declared_variables()
        plan = env.root / "upload_plan.json"
        plan.write_text(seq.to_json(), encoding="utf-8")

        code = _run_main([
            "--mode", "full", "--plan", str(plan),
            "--output-dir", str(env.root / "out"),
            "--link-timeout", "8", "--download-timeout", "20",
        ])
        assert code == 0, code
        summary = json.loads((_latest_run(env.root / "out") / "run_summary.json")
                             .read_text(encoding="utf-8"))
        result = summary["results"][0]
        assert result["status"] == "succeeded", result
        assert result["planning"]["source"] == "external"
        assert result["download"]["status"] == "succeeded", result["download"]
        assert result["download"]["planning"]["source"] == "rule"
    return "已校验上传计划可直接用于 full；下载阶段按分享页重新规划"


def case_illegal_model_falls_back() -> str:
    with FixtureServer() as server, _Env() as env:
        CONFIG["llm_enabled"] = True
        budget.configure(0)
        reset_llm_stats()
        url = server.base_url + "/auto.html"
        xlsx = _xlsx(env.root / "in.xlsx", url)
        with patch("training.analyzer._default_llm_call", side_effect=_illegal_plan):
            code = _run_main([
                "--mode", "full", "--input", str(xlsx), "--url", url,
                "--output-dir", str(env.root / "out"), "--plan-rounds", "2",
                "--link-timeout", "8", "--download-timeout", "20", "--delay", "0",
            ])
        assert code == 0, code
        summary = json.loads((_latest_run(env.root / "out") / "run_summary.json")
                             .read_text(encoding="utf-8"))
        result = summary["results"][0]
        assert result["status"] == "succeeded", result
        assert result["planning"]["source"] == "rule_fallback", result["planning"]
        assert "动作不在白名单" in result["planning"]["llm_error"], result["planning"]
        assert result["planning"]["llm_rounds"] == 2, result["planning"]
        assert _seq_source(url, "upload") == "rule", "非法响应不得被落库执行"
        assert llm_stats()["calls"] >= 2
    return "非法模型计划两轮后降级到规则，未执行 eval_js；来源=rule"


def case_budget_exhausted_degrades() -> str:
    with FixtureServer() as server, _Env() as env:
        CONFIG["llm_enabled"] = True
        budget.configure(1)
        reset_llm_stats()
        url = server.base_url + "/click.html"
        xlsx = _xlsx(env.root / "in.xlsx", url)
        with patch("training.analyzer._default_llm_call", side_effect=_valid_plan):
            code = _run_main([
                "--mode", "full", "--input", str(xlsx), "--url", url,
                "--output-dir", str(env.root / "out"), "--plan-rounds", "1",
                "--llm-max-calls", "1",
                "--link-timeout", "8", "--download-timeout", "20", "--delay", "0",
            ])
        assert code == 0, code
        summary = json.loads((_latest_run(env.root / "out") / "run_summary.json")
                             .read_text(encoding="utf-8"))
        result = summary["results"][0]
        assert result["planning"]["source"] == "llm", result["planning"]
        assert result["planning"]["llm_calls"] == 1
        down_plan = result["download"]["planning"]
        assert down_plan["source"] == "rule_fallback", down_plan
        assert down_plan["budget_rejected"] >= 1, down_plan
        assert "预算" in down_plan["llm_error"], down_plan
        assert result["download"]["status"] == "succeeded"
    return "预算 1 次：上传用模型，下载降级到规则并记录预算拒绝"


def case_no_key_uses_rule() -> str:
    with FixtureServer() as server, _Env() as env:
        CONFIG["llm_enabled"] = False
        reset_llm_stats()
        url = server.base_url + "/auto.html"
        xlsx = _xlsx(env.root / "in.xlsx", url)
        with patch("training.analyzer._default_llm_call", side_effect=_raise_if_called):
            code = _run_main([
                "--mode", "full", "--input", str(xlsx), "--url", url,
                "--output-dir", str(env.root / "out"),
                "--link-timeout", "8", "--download-timeout", "20", "--delay", "0",
            ])
        assert code == 0, code
        summary = json.loads((_latest_run(env.root / "out") / "run_summary.json")
                             .read_text(encoding="utf-8"))
        result = summary["results"][0]
        assert result["planning"]["source"] == "rule", result["planning"]
        assert result["planning"]["model_enabled"] is False
        assert result["download"]["planning"]["source"] == "rule"
        assert llm_stats()["calls"] == 0
    return "无 key：来源=rule，模型调用 0 次"


def case_replay_never_calls_model() -> str:
    with FixtureServer() as server, _Env() as env:
        CONFIG["llm_enabled"] = False
        url = server.base_url + "/auto.html"
        xlsx = _xlsx(env.root / "in.xlsx", url)
        code = _run_main([
            "--mode", "full", "--input", str(xlsx), "--url", url,
            "--output-dir", str(env.root / "out"),
            "--link-timeout", "8", "--download-timeout", "20", "--delay", "0",
        ])
        assert code == 0, code

        CONFIG["llm_enabled"] = True
        reset_llm_stats()
        service_id = store.find_service_id(url)
        manager = SessionManager()
        try:
            with patch("training.analyzer._default_llm_call", side_effect=_raise_if_called):
                up = replay_upload(
                    service_id, store=store, manager=manager,
                    run_dir=env.root / "replay", link_timeout_ms=8000,
                )
                assert up["status"] == "succeeded", up
                down = replay_download(
                    service_id, up["share_url"], store=store, manager=manager,
                    run_dir=env.root / "replay",
                    artifact_id=up.get("artifact_id", ""),
                    expected_sha256=up["test_file"]["sha256"],
                    expected_size=up["test_file"]["size_bytes"],
                    timeout_ms=20000,
                )
                assert down["status"] == "succeeded", down
        finally:
            manager.close()
        assert llm_stats()["calls"] == 0, llm_stats()
    return "启用模型后回放仍 0 次调用，上传/下载哈希通过"


def case_retrain_uses_planner() -> str:
    with FixtureServer() as server, _Env() as env:
        CONFIG["llm_enabled"] = True
        budget.configure(0)
        reset_llm_stats()
        service = {"url": server.base_url + "/click.html", "domain": "127.0.0.1"}
        manager = SessionManager()
        try:
            with patch("training.analyzer._default_llm_call", side_effect=_valid_plan):
                result = train_upload(
                    service, manager=manager, store=store, planner=Planner.from_config(1),
                    run_dir=env.root / "retrain", output_dir=env.root / "out",
                    link_timeout_ms=8000, run_mode="retrain_upload",
                )
        finally:
            manager.close()
        assert result["status"] == "succeeded", result
        assert result["planning"]["source"] == "llm", result["planning"]
        assert result["sequence"]["is_current"] is False, "重训候选不应直接晋级"
        assert llm_stats()["calls"] == 1
    return "重训走统一规划器；新版本 source=llm 且未抢当前指针"


def main() -> int:  # noqa: A001 - 与其它 check_*.py 保持一致
    check("F11 模拟模型 → full 端到端", case_model_drives_full)
    check("F11 full 接受已校验计划", case_full_accepts_validated_plan)
    check("F11 非法模型响应降级", case_illegal_model_falls_back)
    check("F11 预算超限降级", case_budget_exhausted_degrades)
    check("F11 无 key 走规则", case_no_key_uses_rule)
    check("F11 回放不调用模型", case_replay_never_calls_model)
    check("F11 重训走统一规划器", case_retrain_uses_planner)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n[结果] {passed}/{len(RESULTS)} 通过")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())

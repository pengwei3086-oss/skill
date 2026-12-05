"""T02 回归：凭据脱敏（F02）与下载目录约束（F03）。

契约只覆盖两个最小样例，这里补齐正反例：userinfo 的多种写法必须消失，
而**合法**的 DOWNLOAD_DIR 下载不能被误伤。

运行：python -m training.tests.check_t02
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training.executor import _save_dir_for
from training.models import OperationSequence, OperationStep
from training.plan_validator import _check_params
from training.runlog import mask_text

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, detail or ""))
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} — {type(exc).__name__}: {exc}")


def _leaks(text: str, secrets: tuple[str, ...]) -> list[str]:
    return [s for s in secrets if s in text]


def case_userinfo_removed() -> str:
    text = mask_text("proxy=https://audit-user:SYNTHETIC-PASSWORD@example.com/share/test")
    leaks = _leaks(text, ("audit-user", "SYNTHETIC-PASSWORD"))
    assert not leaks, (leaks, text)
    assert "example.com" in text, text
    return text


def case_userinfo_variants() -> str:
    samples = {
        "HTTPS://User:Pass@Example.com/s/tok": ("User", "Pass"),
        "http://u%40er:p%3Ass@example.com/x": ("u%40er", "p%3Ass"),
        "https://only-user@example.com": ("only-user",),
        "https://user:pass@example.com:8443/x?k=1": ("user", "pass"),
    }
    seen = []
    for raw, secrets in samples.items():
        out = mask_text(raw)
        leaks = _leaks(out, secrets)
        assert not leaks, (raw, leaks, out)
        seen.append(out)
    return "4 种 userinfo 写法均已移除"


def case_host_and_port_preserved() -> str:
    out = mask_text("https://example.com:8443/a/b?token=x")
    assert "example.com:8443" in out, out
    assert "token=x" not in out and "/a/b" not in out, out
    default = mask_text("https://example.com:443/a")
    assert "example.com" in default and ":443" not in default, default
    return "非默认端口保留、默认端口归一、路径查询被抹掉"


def case_normal_text_untouched() -> str:
    text = "上传完成 share=https://www.hostize.com/s/TOK"
    out = mask_text(text)
    assert out.startswith("上传完成 share=https://www.hostize.com"), out
    assert "TOK" not in out, out
    plain = "普通文本，不含凭据"
    assert mask_text(plain) == plain
    return "普通文本保留，分享 token 仍被抹掉"


def case_save_dir_defaults_to_download_dir() -> str:
    root = Path(tempfile.mkdtemp(prefix="t02-")) / "downloads"
    step = OperationStep(1, "download", value="<SHARE_URL>")
    assert _save_dir_for(step, {"DOWNLOAD_DIR": str(root)}) == root
    step2 = OperationStep(1, "download", value="<SHARE_URL>", params={"save_to": "DOWNLOAD_DIR"})
    assert _save_dir_for(step2, {"DOWNLOAD_DIR": str(root)}) == root
    return "省略/显式 DOWNLOAD_DIR 均返回本次目录（正例）"


def case_save_dir_rejects_escape() -> str:
    root = Path(tempfile.mkdtemp(prefix="t02-")) / "downloads"
    bad = [
        str(Path(tempfile.mkdtemp(prefix="t02-out-")) / "outside"),
        "../escape",
        "..\\escape",
        "TEST_FILE",
        "DOWNLOAD_DIR/sub",
        "/etc",
    ]
    for value in bad:
        step = OperationStep(1, "download", value="<SHARE_URL>", params={"save_to": value})
        try:
            got = _save_dir_for(step, {"DOWNLOAD_DIR": str(root), "TEST_FILE": "C:/x.txt"})
        except Exception:  # noqa: BLE001 - 期望被拒绝
            continue
        raise AssertionError(f"save_to={value!r} 未被拒绝，返回 {got}")
    return f"{len(bad)} 种越界写法全部拒绝"


def case_save_dir_requires_download_dir() -> str:
    step = OperationStep(1, "download", value="<SHARE_URL>")
    try:
        _save_dir_for(step, {})
    except Exception:  # noqa: BLE001
        return "缺少 DOWNLOAD_DIR 时拒绝"
    raise AssertionError("没有 DOWNLOAD_DIR 时不应返回目录")


def case_plan_validator_and_contract_reject() -> str:
    step = OperationStep(1, "download", value="<SHARE_URL>",
                         params={"save_to": "C:/outside/x"})
    problems: list[str] = []
    _check_params(step, problems)
    assert any("只允许 DOWNLOAD_DIR" in p for p in problems), problems

    seq = OperationSequence(
        site_url="https://example.com", domain="example.com", seq_type="download",
        status="verified",
        steps=[
            OperationStep(1, "navigate", value="https://example.com"),
            OperationStep(2, "download", value="<SHARE_URL>",
                          params={"save_to": "../escape"}),
        ],
        variables=["SHARE_URL"],
    )
    assert any("save_to 只允许 DOWNLOAD_DIR" in p for p in seq.problems()), seq.problems()

    good = OperationSequence(
        site_url="https://example.com", domain="example.com", seq_type="download",
        status="verified",
        steps=[
            OperationStep(1, "navigate", value="https://example.com"),
            OperationStep(2, "download", value="<SHARE_URL>",
                          params={"save_to": "DOWNLOAD_DIR"}),
        ],
        variables=["SHARE_URL", "DOWNLOAD_DIR"],
    )
    assert not [p for p in good.problems() if "save_to" in p], good.problems()
    return "规划层、契约层、执行层都拒绝越界；合法写法不误伤"


def main() -> int:
    check("脱敏：userinfo 移除", case_userinfo_removed)
    check("脱敏：userinfo 多种写法", case_userinfo_variants)
    check("脱敏：host/port 保留", case_host_and_port_preserved)
    check("脱敏：普通文本不受影响", case_normal_text_untouched)
    check("目录：默认 DOWNLOAD_DIR（正例）", case_save_dir_defaults_to_download_dir)
    check("目录：越界写法全拒绝", case_save_dir_rejects_escape)
    check("目录：缺少 DOWNLOAD_DIR 拒绝", case_save_dir_requires_download_dir)
    check("目录：三层校验一致", case_plan_validator_and_contract_reject)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
"""T01 回归：验收前置的精确匹配与可执行判定（F01/F04）。

补充独立契约只覆盖负例的部分，这里同时固定正例，避免"修好失败用例"变成
"把所有序列都判成不可执行"。

运行：python -m training.tests.check_t01
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training.models import Condition, OperationSequence, OperationStep
from training.verify_all import _match_service, _norm_url, run_case

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, detail or ""))
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} — {type(exc).__name__}: {exc}")


def _seq(seq_type: str, status: str, *, steps=None, schema_version: int = 2) -> OperationSequence:
    seq = OperationSequence(
        site_url="https://example.com/Upload?k=A",
        domain="example.com",
        seq_type=seq_type,
        status=status,
        steps=steps if steps is not None else [OperationStep(1, "navigate", value="<ENTRY_URL>")],
        schema_version=schema_version,
    )
    seq.variables = ["ENTRY_URL"]
    return seq


class _Store:
    def __init__(self, upload: OperationSequence | None, download: OperationSequence | None) -> None:
        self._pair = {"upload": upload, "download": download}

    def current_sequence(self, service_id: str, seq_type: str):
        return self._pair.get(seq_type)


def _run(store, *, offline: bool = True) -> dict:
    case = {
        "key": "row1:https://example.com/Upload?k=A",
        "url": "https://example.com/Upload?k=A",
        "domain": "example.com",
        "service_id": "srv_x",
    }
    tmp = tempfile.mkdtemp(prefix="t01-")
    return run_case(
        case, store=store, manager=None, run_dir=Path(tmp), probe={}, offline=offline,
        link_timeout_ms=100, download_timeout_ms=100,
    )


def case_verified_pair_is_ready() -> str:
    result = _run(_Store(_seq("upload", "verified"), _seq("download", "verified")))
    assert result["status"] == "ready", result["status"]
    assert all(c["ok"] for c in result["checks"][:3]), [c for c in result["checks"] if not c["ok"]]
    assert result["sequence"]["upload"]["executable"] is True
    assert result["sequence"]["download"]["executable"] is True
    return "verified 双表 → ready（正例，未被过度拦截）"


def case_generated_is_blocked() -> str:
    result = _run(_Store(_seq("upload", "generated"), _seq("download", "generated")))
    assert result["status"] == "blocked", result["status"]
    assert result["checks"][1]["ok"] is False and result["checks"][2]["ok"] is False
    assert result["sequence"]["upload"]["executable"] is False
    return "generated → blocked，executable=False"


def case_stale_is_blocked() -> str:
    result = _run(_Store(_seq("upload", "stale"), _seq("download", "stale")))
    assert result["status"] == "blocked", result["status"]
    assert "NOT_VERIFIED(stale)" in result["reason"] or any(
        "stale" in p for p in result["sequence"]["problems"]
    ), result["sequence"]["problems"]
    return "stale → blocked"


def case_invalid_structure_is_blocked() -> str:
    """verified 但结构非法（步骤为空）也不能就绪。"""
    empty = OperationSequence(
        site_url="https://example.com/Upload?k=A", domain="example.com",
        seq_type="upload", status="verified", steps=[],
    )
    result = _run(_Store(empty, _seq("download", "verified")))
    assert result["status"] == "blocked", result["status"]
    assert result["checks"][1]["ok"] is False
    return "verified+空步骤 → blocked（结构校验生效）"


def case_type_mismatch_is_blocked() -> str:
    """上传表被当成下载表返回时不能就绪。"""
    result = _run(_Store(_seq("upload", "verified"), _seq("upload", "verified")))
    assert result["status"] == "blocked", result["status"]
    assert result["checks"][2]["ok"] is False
    return "下载位拿到 upload 表 → blocked（类型校验生效）"


def case_online_never_starts_without_executable() -> str:
    """非就绪序列在线也不得启动动作（这里 manager=None，若启动会抛错）。"""
    result = _run(_Store(_seq("upload", "generated"), _seq("download", "generated")), offline=False)
    assert result["status"] == "skipped", result["status"]
    assert result["reason"] == "NO_EXECUTABLE_SEQUENCE", result["reason"]
    return "在线前置失败 → skipped/NO_EXECUTABLE_SEQUENCE，未启动浏览器"


def case_norm_url_preserves_path_case() -> str:
    a = _norm_url("https://EXAMPLE.com/Upload?k=A")
    b = _norm_url("https://example.com/upload?k=a")
    assert a != b, (a, b)
    assert a == "https://example.com/Upload?k=A", a
    assert _norm_url("https://example.com:443/Upload?k=A") == a
    assert _norm_url("http://example.com:8080/Upload?k=A#frag") == "http://example.com:8080/Upload?k=A"
    assert _norm_url("https://example.com") == _norm_url("https://example.com/")
    return f"路径/查询大小写保留：{a}"


def case_match_exact_only_by_default() -> str:
    row = {"entry_url": "https://example.com/Upload?key=A", "domain": "example.com",
           "service_id": "srv_a"}
    by_url = {_norm_url(row["entry_url"]): row}
    by_domain = {"example.com": row}
    assert _match_service("https://example.com/Upload?key=A", by_url, by_domain) is row
    assert _match_service("https://example.com/upload?key=a", by_url, by_domain) is None
    assert _match_service("https://example.com/Other", by_url, by_domain) is None
    # 显式别名才允许同域回退
    assert _match_service(
        "https://example.com/Other", by_url, by_domain, allow_domain_alias=True
    ) is row
    return "精确匹配命中；不同路径不按域名回退；别名需显式开启"


def main() -> int:
    check("正例：verified 双表就绪", case_verified_pair_is_ready)
    check("负例：generated 不就绪", case_generated_is_blocked)
    check("负例：stale 不就绪", case_stale_is_blocked)
    check("负例：结构非法不就绪", case_invalid_structure_is_blocked)
    check("负例：类型不符不就绪", case_type_mismatch_is_blocked)
    check("在线：不可执行不启动", case_online_never_starts_without_executable)
    check("URL 规范化保留路径大小写", case_norm_url_preserves_path_case)
    check("服务匹配默认精确", case_match_exact_only_by_default)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
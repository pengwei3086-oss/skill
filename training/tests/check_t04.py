"""T04 回归：合法 HTML 原文件与未知 schema_version（F09、F10）。

对应独立契约：
- ``test_matching_html_artifact_is_valid_file``
- ``test_unknown_schema_version_rejected``

这里补正反例，确保修复不是靠放宽判定：
- 原文件是 HTML 且字节/SHA-256 精确匹配 → 通过；
- HTML 错误页、同尺寸错内容、缺哈希、字节不符 → 必须失败；
- 直链下载的 text/html 只有“受信原哈希匹配”才允许落盘，落地页仍拒绝；
- schema_version=999/1/"abc" 在构造校验、JSON 解析、库内加载、回放、执行、入库各处都被拒绝；
- 当前版本（2）的正常次序表不受影响。

运行：python -m training.tests.check_t04
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training import store
from training.config import CONFIG, set_output_dir
from training.errors import (
    InputError,
    InvalidDownloadError,
    PlanValidationError,
)
from training.executor import download_direct, execute_sequence, verify_file
from training.models import (
    OperationSequence,
    OperationStep,
    UnsupportedSchemaVersion,
    validate_sequence,
)
from training.replay import load_sequence_for_replay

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
    """临时输出目录 + CONFIG 还原。"""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t04-")
        self.root = Path(self.tmp.name)
        self.old = dict(CONFIG)

    def __enter__(self):
        set_output_dir(self.root)
        return self

    def __exit__(self, *exc):
        CONFIG.clear()
        CONFIG.update(self.old)
        self.tmp.cleanup()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


HTML = b"<!doctype html><html><body><h1>user artifact</h1><p>real content</p></body></html>"
OTHER_HTML = b"<!doctype html><html><body><h1>404</h1><p>file not found</p></body></html>"


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def _seq(version: int = 2, **kwargs) -> OperationSequence:
    params = dict(
        site_url="https://example.test",
        domain="example.test",
        seq_type="upload",
        steps=[OperationStep(1, "navigate", value="https://example.test")],
    )
    params.update(kwargs)
    return OperationSequence(schema_version=version, **params)


# --------------------------------------------------------------------------- #
# F09：verify_file 与直链下载
# --------------------------------------------------------------------------- #
def case_matching_html_passes() -> str:
    with _Env() as env:
        path = _write(env.root / "artifact.html", HTML)
        result = verify_file({"sha256": _sha(HTML), "size_bytes": len(HTML)}, path)
        assert result["ok"], result["reasons"]
        assert result["is_html"] is True, "HTML 标记应保留，便于诊断"
        assert result["sha256"] == _sha(HTML)
    return "HTML 原文件哈希匹配即通过（仍标记 is_html）"


def case_error_page_with_original_hash_fails() -> str:
    with _Env() as env:
        path = _write(env.root / "error.html", OTHER_HTML)
        result = verify_file({"sha256": _sha(HTML), "size_bytes": len(HTML)}, path)
        assert not result["ok"], "错误页不能因为也是 HTML 就通过"
        assert any("SHA-256 不一致" in r for r in result["reasons"]), result["reasons"]
        assert any("HTML" in r for r in result["reasons"]), "失败原因应说明内容是 HTML"
    return "HTML 错误页因哈希不符被拒，并说明是 HTML"


def case_same_size_wrong_html_fails() -> str:
    with _Env() as env:
        fake = HTML.replace(b"real content", b"fake content")
        assert len(fake) == len(HTML)
        path = _write(env.root / "same-size.html", fake)
        result = verify_file({"sha256": _sha(HTML), "size_bytes": len(HTML)}, path)
        assert not result["ok"]
        assert any("SHA-256 不一致" in r for r in result["reasons"]), result["reasons"]
    return "同尺寸不同内容仍被哈希拦下"


def case_missing_hash_fails_even_when_size_matches() -> str:
    with _Env() as env:
        path = _write(env.root / "artifact.html", HTML)
        result = verify_file({"size_bytes": len(HTML)}, path)
        assert not result["ok"]
        assert any("缺少期望的 SHA-256" in r for r in result["reasons"]), result["reasons"]
    return "缺哈希一律失败（字节数不足以下结论）"


def case_size_mismatch_fails() -> str:
    with _Env() as env:
        path = _write(env.root / "artifact.html", HTML)
        result = verify_file({"sha256": _sha(HTML), "size_bytes": len(HTML) + 10}, path)
        assert not result["ok"]
        assert any("字节数不一致" in r for r in result["reasons"]), result["reasons"]
    return "字节数不符被拒"


def case_plain_text_still_passes() -> str:
    with _Env() as env:
        data = b"plain test artifact\nline 2\n"
        path = _write(env.root / "artifact.txt", data)
        result = verify_file({"sha256": _sha(data), "size_bytes": len(data)}, path)
        assert result["ok"] and result["is_html"] is False
    return "非 HTML 正常文件不受影响"


class _Response:
    def __init__(self, body: bytes, status: int = 200, ctype: str = "text/html"):
        self.status = status
        self.headers = {"content-type": ctype}
        self._body = body

    def body(self) -> bytes:
        return self._body


class _Request:
    def __init__(self, response: _Response):
        self._response = response

    def get(self, url, timeout=None):  # noqa: ARG002
        return self._response


class _Context:
    def __init__(self, response: _Response):
        self.request = _Request(response)


class _Session:
    def __init__(self, response: _Response):
        self.context = _Context(response)


def case_direct_html_requires_trusted_hash() -> str:
    with _Env() as env:
        session = _Session(_Response(HTML))
        target = download_direct(
            session, "https://example.test/s/x", env.root / "dl", expected_sha256=_sha(HTML)
        )
        assert Path(target).read_bytes() == HTML, "哈希匹配的 HTML 应允许落盘"

        try:
            download_direct(
                _Session(_Response(OTHER_HTML)), "https://example.test/s/y",
                env.root / "dl2", expected_sha256=_sha(HTML),
            )
        except InvalidDownloadError:
            pass
        else:
            raise AssertionError("哈希不符的 HTML 落地页必须被拒绝")

        try:
            download_direct(
                _Session(_Response(HTML)), "https://example.test/s/z", env.root / "dl3"
            )
        except InvalidDownloadError:
            pass
        else:
            raise AssertionError("没有受信哈希时 text/html 必须按落地页拒绝")
    return "受信 HTML 可落盘；错哈希/无哈希的 HTML 被拒"


# --------------------------------------------------------------------------- #
# F10：schema_version
# --------------------------------------------------------------------------- #
def case_problems_reject_unknown_version() -> str:
    for version in (999, 1, 0, -1):
        seq = _seq(version)
        problems = seq.problems()
        assert problems, f"schema_version={version} 不应被接受"
        assert any("schema_version" in p for p in problems), problems
        assert validate_sequence(seq) == problems
    return "999/1/0/-1 均由 problems()/validate_sequence() 拒绝"


def case_current_version_unaffected() -> str:
    seq = _seq(2)
    problems = [p for p in seq.problems() if "schema_version" in p]
    assert not problems, problems
    return "v2 正常次序表没有版本类问题"


def case_from_json_unknown_version_raises() -> str:
    payload = _seq(999).to_dict()
    text = json.dumps(payload)
    try:
        OperationSequence.from_json(text)
    except UnsupportedSchemaVersion as exc:
        assert "999" in str(exc)
    else:
        raise AssertionError("未知版本必须在解析阶段拒绝")

    for bad in ("abc", "2x", [2]):
        data = _seq(2).to_dict()
        data["schema_version"] = bad
        try:
            OperationSequence.from_dict(data)
        except UnsupportedSchemaVersion:
            pass
        else:
            raise AssertionError(f"非整数版本 {bad!r} 必须拒绝")
    return "from_json/from_dict 对 999、字符串、列表版本均抛 UnsupportedSchemaVersion"


def case_replay_json_path_rejects() -> str:
    with _Env() as env:
        path = env.root / "future.json"
        path.write_text(json.dumps(_seq(999, status="verified").to_dict()), encoding="utf-8")
        try:
            load_sequence_for_replay(None, "srv_x", "upload", json_path=str(path))
        except (InputError, PlanValidationError):
            pass
        else:
            raise AssertionError("回放加载未知版本 JSON 必须拒绝")
    return "replay JSON 加载路径拒绝未知版本"


def case_store_load_rejects_unknown_column_and_body() -> str:
    with _Env() as env:
        store.init_db()
        sid = store.upsert_service({"url": "https://example.test", "domain": "example.test"})
        seq = _seq(2, status="verified")
        seq.variables = seq.declared_variables()
        saved = store.save_sequence(sid, seq)
        conn = store.connect()
        try:
            conn.execute(
                "UPDATE sequences SET schema_version=999 WHERE sequence_id=?",
                (saved.sequence_id,),
            )
        finally:
            conn.close()
        try:
            store.get_sequence(saved.sequence_id)
        except PlanValidationError as exc:
            assert "schema_version" in exc.message, exc.message
        else:
            raise AssertionError("库内列版本 999 必须拒绝")

        future_body = seq.to_dict()
        future_body["schema_version"] = 999
        conn = store.connect()
        try:
            conn.execute(
                "UPDATE sequences SET schema_version=2, steps_json=? WHERE sequence_id=?",
                (json.dumps(future_body), saved.sequence_id),
            )
        finally:
            conn.close()
        try:
            store.get_sequence(saved.sequence_id)
        except PlanValidationError as exc:
            assert "steps_json" in exc.message, exc.message
        else:
            raise AssertionError("库内 JSON 体版本 999 必须拒绝")
    return "库里列版本与 JSON 体版本不一致时均拒绝加载"


def case_save_and_execute_reject() -> str:
    with _Env() as env:
        store.init_db()
        sid = store.upsert_service({"url": "https://example.test", "domain": "example.test"})
        seq = _seq(999)
        try:
            store.save_sequence(sid, seq)
        except PlanValidationError:
            pass
        else:
            raise AssertionError("入库前必须拒绝未知版本")

        try:
            execute_sequence(seq, {"ENTRY_URL": "https://example.test"}, None)
        except PlanValidationError:
            pass
        else:
            raise AssertionError("执行前必须拒绝未知版本")
    return "入库与执行入口均拒绝未知版本"


def case_valid_json_and_store_roundtrip() -> str:
    with _Env() as env:
        store.init_db()
        sid = store.upsert_service({"url": "https://example.test", "domain": "example.test"})
        seq = _seq(2, status="verified")
        seq.variables = seq.declared_variables()
        saved = store.save_sequence(sid, seq)
        loaded = store.get_sequence(saved.sequence_id)
        assert loaded is not None and loaded.schema_version == 2
        assert not loaded.problems(), loaded.problems()
    return "v2 正常次序表可入库、可加载"


def main() -> int:
    check("F09 HTML 原文件哈希匹配通过", case_matching_html_passes)
    check("F09 HTML 错误页被拒", case_error_page_with_original_hash_fails)
    check("F09 同尺寸错内容被拒", case_same_size_wrong_html_fails)
    check("F09 缺哈希仍失败", case_missing_hash_fails_even_when_size_matches)
    check("F09 字节不符被拒", case_size_mismatch_fails)
    check("F09 普通文件不受影响", case_plain_text_still_passes)
    check("F09 直链 HTML 需受信哈希", case_direct_html_requires_trusted_hash)
    check("F10 problems 拒绝未知版本", case_problems_reject_unknown_version)
    check("F10 当前版本不受影响", case_current_version_unaffected)
    check("F10 JSON 解析拒绝未知版本", case_from_json_unknown_version_raises)
    check("F10 回放 JSON 路径拒绝", case_replay_json_path_rejects)
    check("F10 库内加载拒绝", case_store_load_rejects_unknown_column_and_body)
    check("F10 入库与执行拒绝", case_save_and_execute_reject)
    check("F10 v2 往返正常", case_valid_json_and_store_roundtrip)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
